#!/usr/bin/env python3
"""WeChat ClawBot (iLink Bot) API & CDN helper for Muse.

The bot token never appears in this file or in logs. Inside a Muse agent
turn it is obtained via Muse's dynamic_credentials surrogate helper
(`custom.weixin-clawbot`, bearer_header placement on ilinkai.weixin.qq.com);
for local testing outside Muse, WX_BOT_TOKEN may be supplied via env var.
Never print request headers or raw tokens/surrogates.
"""
import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import wx_crypto  # noqa: E402

CREDENTIAL = "custom.weixin-clawbot"
DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
CHANNEL_VERSION = "2.4.10"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)  # 132106
DEFAULT_BOT_AGENT = "OpenClaw"
STALE_TOKEN_ERRCODE = -14

DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MB default (CDN max 100 MB)

# Protocol enums (mirrors @tencent-weixin/openclaw-weixin src/api/types.ts)
UPLOAD_IMAGE = 1
UPLOAD_VIDEO = 2
UPLOAD_FILE = 3
UPLOAD_VOICE = 4

MSG_TYPE_USER = 1
MSG_TYPE_BOT = 2

ITEM_TEXT = 1
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5

MSG_STATE_FINISH = 2
TYPING_START = 1
TYPING_CANCEL = 2

_CJK_RE = re.compile(r"[\u2E80-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF]")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _scrub(text: str, secret: str) -> str:
    text = str(text or "")
    if secret and secret in text:
        return text.replace(secret, "<redacted>")
    return text


def _get_token() -> str:
    env_tok = os.environ.get("WX_BOT_TOKEN", "").strip()
    if env_tok:
        return env_tok
    muse_bin = "/opt/muse/skills/custom-connector-setup/bin"
    if muse_bin not in sys.path:
        sys.path.insert(0, muse_bin)
    from dynamic_credentials import dynamic_credential_entry  # type: ignore
    return str(dynamic_credential_entry(CREDENTIAL)["surrogate"]).strip()


def _local_cfg_value(key: str) -> str:
    relay_dir = os.environ.get(
        "WX_RELAY_DIR", os.path.expanduser("~/workspace/weixin-relay")
    )
    try:
        with open(os.path.join(relay_dir, "local.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get(key):
            return str(data[key]).strip()
    except Exception:
        pass
    return ""


def _base_url(override: str = None) -> str:
    url = (
        override
        or os.environ.get("WX_BASE_URL")
        or _local_cfg_value("base_url")
        or DEFAULT_BASE_URL
    ).strip()
    return url.rstrip("/")


def _cdn_base_url(override: str = None) -> str:
    url = (
        override
        or os.environ.get("WX_CDN_BASE_URL")
        or _local_cfg_value("cdn_base_url")
        or DEFAULT_CDN_BASE_URL
    ).strip()
    return url.rstrip("/")


def random_wechat_uin() -> str:
    """X-WECHAT-UIN header: random uint32 -> decimal string -> base64."""
    val = struct.unpack(">I", os.urandom(4))[0]
    return base64.b64encode(str(val).encode("utf-8")).decode("ascii")


def build_base_info() -> dict:
    return {
        "channel_version": CHANNEL_VERSION,
        "bot_agent": os.environ.get("WX_BOT_AGENT", DEFAULT_BOT_AGENT).strip()
                     or DEFAULT_BOT_AGENT,
    }


def _build_headers(token: str) -> dict:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": random_wechat_uin(),
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
    }
    if token:
        headers["Authorization"] = (
            token if token.lower().startswith("bearer ") else ("Bearer " + token)
        )
    route_tag = os.environ.get("WX_ROUTE_TAG", "").strip()
    if route_tag:
        headers["SKRouteTag"] = route_tag
    return headers


def sanitize_filename(name: str, fallback: str = "file",
                      ext_hint: str = "", max_bytes: int = 180) -> str:
    """Make a safe single-segment filename capped by UTF-8 byte length."""
    raw = os.path.basename((name or "").replace("\\", "/")).strip()
    cleaned = []
    for ch in raw:
        if ord(ch) < 32 or ch in '<>:"/\\|?*':
            cleaned.append("_")
        else:
            cleaned.append(ch)
    safe = "".join(cleaned).strip().lstrip(".")
    if not safe or safe in (".", ".."):
        safe = fallback or "file"
    stem, ext = os.path.splitext(safe)
    if not ext and ext_hint:
        hint = ext_hint.strip()
        if hint and not hint.startswith("."):
            hint = "." + hint
        hint = "".join(ch for ch in hint if ord(ch) >= 32 and ch not in '<>:"/\\|?* ')
        if len(hint) <= 16:
            ext = hint
    if not stem:
        stem = fallback or "file"
    ext_bytes = ext.encode("utf-8")
    if len(ext_bytes) >= max_bytes:
        ext = ""
        ext_bytes = b""
    budget = max_bytes - len(ext_bytes)
    out_chars = []
    used = 0
    for ch in stem:
        n = len(ch.encode("utf-8"))
        if used + n > budget:
            break
        out_chars.append(ch)
        used += n
    stem_trimmed = "".join(out_chars).rstrip(". ") or "file"
    return stem_trimmed + ext


def sniff_extension(data: bytes, default_ext: str = "") -> str:
    """Detect common image/video/audio/doc extensions from magic bytes."""
    if not data or len(data) < 12:
        return default_ext
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    if data.startswith(b"%PDF-"):
        return ".pdf"
    if data[4:8] == b"ftyp":
        return ".mp4"
    if data.startswith((b"\x02#!SILK_V3", b"#!SILK_V3")):
        return ".silk"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3")):
        return ".mp3"
    return default_ext


def filter_markdown(text: str) -> str:
    """Strip markdown constructs that render poorly in WeChat ClawBot.

    Matches @tencent-weixin/openclaw-weixin StreamingMarkdownFilter rules:
    keeps code fences, inline code, tables, horizontal rules, **bold**, and
    non-CJK italics; strips H5/H6 hashes, markdown image tags, and CJK
    italic/bold-italic wrappers (*中文*, ***中文***, _中文_, ___中文___).
    """
    if not text:
        return ""
    lines = text.splitlines(keepends=True)
    out_lines = []
    in_fence = False
    for line in lines:
        stripped = line.lstrip(" \t")
        if stripped.startswith("```"):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        # Strip H5 / H6 prefixes (##### / ###### )
        line = re.sub(r"^#{5,6} ", "", line)
        # Strip inline markdown images ![alt](url)
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
        # Strip ***...*** or ___...___ when wrapping CJK
        line = re.sub(
            r"\*\*\*([^*]+)\*\*\*",
            lambda m: m.group(1) if _CJK_RE.search(m.group(1)) else m.group(0),
            line,
        )
        line = re.sub(
            r"___([^_]+)___",
            lambda m: m.group(1) if _CJK_RE.search(m.group(1)) else m.group(0),
            line,
        )
        # Strip single *...* or _..._ when wrapping CJK (preserve **bold**)
        line = re.sub(
            r"(?<!\*)\*(?!\*)([^*\n]+)(?<!\*)\*(?!\*)",
            lambda m: m.group(1) if _CJK_RE.search(m.group(1)) else m.group(0),
            line,
        )
        line = re.sub(
            r"(?<!_)_(?!_)([^_\n]+)(?<!_)_(?!_)",
            lambda m: m.group(1) if _CJK_RE.search(m.group(1)) else m.group(0),
            line,
        )
        out_lines.append(line)
    return "".join(out_lines)


def post_api(endpoint: str, payload: dict, base_url: str = None,
             http_timeout: float = 20.0, treat_timeout_empty: bool = False) -> dict:
    """POST JSON to an iLink Bot endpoint with auth headers and NoRedirect."""
    token = _get_token()
    url = _base_url(base_url) + "/" + endpoint.lstrip("/")
    body_obj = dict(payload)
    body_obj["base_info"] = build_base_info()
    body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers=_build_headers(token), method="POST"
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=http_timeout
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {"ret": 0}
    except (socket.timeout, TimeoutError) as exc:
        if treat_timeout_empty:
            return {"ret": 0, "msgs": [], "timeout": True}
        return {"ret": -1, "errmsg": _scrub(str(exc), token)}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed.setdefault("http_status", exc.code)
                return parsed
        except Exception:
            pass
        return {
            "ret": -1,
            "http_status": exc.code,
            "errmsg": _scrub("HTTP %d: %s" % (exc.code, exc.reason), token),
        }
    except urllib.error.URLError as exc:
        if treat_timeout_empty and isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
            return {"ret": 0, "msgs": [], "timeout": True}
        return {"ret": -1, "errmsg": _scrub(str(exc), token)}
    except Exception as exc:
        return {"ret": -1, "errmsg": _scrub(str(exc), token)}


def is_api_ok(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False
    ret = resp.get("ret", 0)
    errcode = resp.get("errcode", 0)
    return (ret in (0, None)) and (errcode in (0, None))


def is_stale_token(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False
    return (resp.get("errcode") == STALE_TOKEN_ERRCODE
            or resp.get("ret") == STALE_TOKEN_ERRCODE)


def get_updates(get_updates_buf: str = "", timeout_ms: int = 35000,
                base_url: str = None) -> dict:
    """Long-poll ilink/bot/getupdates; client timeout returns empty msgs."""
    http_timeout = max(5.0, (timeout_ms / 1000.0) + 5.0)
    resp = post_api(
        "ilink/bot/getupdates",
        {"get_updates_buf": get_updates_buf or ""},
        base_url=base_url,
        http_timeout=http_timeout,
        treat_timeout_empty=True,
    )
    if resp.get("timeout") and not resp.get("get_updates_buf"):
        resp["get_updates_buf"] = get_updates_buf or ""
    return resp


def _generate_client_id() -> str:
    return "muse-weixin-" + uuid.uuid4().hex[:16]


def send_message_item(to_user_id: str, item: dict, context_token: str = None,
                      base_url: str = None, client_id: str = None) -> dict:
    """Send a single structured MessageItem via ilink/bot/sendmessage."""
    cid = client_id or _generate_client_id()
    msg = {
        "from_user_id": "",
        "to_user_id": to_user_id,
        "client_id": cid,
        "message_type": MSG_TYPE_BOT,
        "message_state": MSG_STATE_FINISH,
        "item_list": [item],
    }
    if context_token:
        msg["context_token"] = context_token
    resp = post_api("ilink/bot/sendmessage", {"msg": msg},
                    base_url=base_url, http_timeout=20.0)
    if is_api_ok(resp):
        return {
            "ok": True,
            "client_id": cid,
            "message_id": str(resp["message_id"]) if resp.get("message_id") is not None else cid,
            "raw": resp,
        }
    return {
        "ok": False,
        "ret": resp.get("ret"),
        "errcode": resp.get("errcode"),
        "description": resp.get("errmsg") or str(resp),
    }


def send_text(to_user_id: str, text: str, context_token: str = None,
              base_url: str = None, filter_md: bool = True) -> dict:
    body = filter_markdown(text) if filter_md else (text or "")
    body = body.strip()
    if not body:
        return {"ok": False, "description": "empty text"}
    return send_message_item(
        to_user_id,
        {"type": ITEM_TEXT, "text_item": {"text": body}},
        context_token=context_token,
        base_url=base_url,
    )


def get_config(ilink_user_id: str, context_token: str = None,
               base_url: str = None) -> dict:
    payload = {"ilink_user_id": ilink_user_id}
    if context_token:
        payload["context_token"] = context_token
    resp = post_api("ilink/bot/getconfig", payload,
                    base_url=base_url, http_timeout=12.0)
    if is_api_ok(resp):
        return {"ok": True, "typing_ticket": resp.get("typing_ticket", ""), "raw": resp}
    return {"ok": False, "description": resp.get("errmsg") or str(resp), "raw": resp}


def send_typing(ilink_user_id: str, typing_ticket: str,
                status: int = TYPING_START, base_url: str = None) -> dict:
    if not typing_ticket:
        return {"ok": False, "description": "missing typing_ticket"}
    resp = post_api(
        "ilink/bot/sendtyping",
        {
            "ilink_user_id": ilink_user_id,
            "typing_ticket": typing_ticket,
            "status": int(status),
        },
        base_url=base_url,
        http_timeout=10.0,
    )
    if is_api_ok(resp):
        return {"ok": True, "raw": resp}
    return {"ok": False, "description": resp.get("errmsg") or str(resp)}


def notify_start(base_url: str = None) -> dict:
    resp = post_api("ilink/bot/msg/notifystart", {},
                    base_url=base_url, http_timeout=10.0)
    return {
        "ok": is_api_ok(resp),
        "stale_token": is_stale_token(resp),
        "raw": resp,
    }


def notify_stop(base_url: str = None) -> dict:
    resp = post_api("ilink/bot/msg/notifystop", {},
                    base_url=base_url, http_timeout=10.0)
    return {
        "ok": is_api_ok(resp),
        "stale_token": is_stale_token(resp),
        "raw": resp,
    }


def build_cdn_download_url(encrypted_query_param: str,
                           cdn_base_url: str = None) -> str:
    return "%s/download?encrypted_query_param=%s" % (
        _cdn_base_url(cdn_base_url),
        urllib.parse.quote(encrypted_query_param, safe=""),
    )


def build_cdn_upload_url(upload_param: str, filekey: str,
                         cdn_base_url: str = None) -> str:
    return "%s/upload?encrypted_query_param=%s&filekey=%s" % (
        _cdn_base_url(cdn_base_url),
        urllib.parse.quote(upload_param, safe=""),
        urllib.parse.quote(filekey, safe=""),
    )


def download_cdn_media(encrypted_query_param: str = "", aes_key=None,
                       full_url: str = "", cdn_base_url: str = None,
                       dest_dir: str = None, filename: str = None,
                       out_path: str = None, default_ext: str = "",
                       max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
                       http_timeout: float = 120.0) -> dict:
    """Download a CDN media blob and AES-128-ECB decrypt it to disk.

    `aes_key` may be None (plain download), raw 16-byte bytes, or the
    base64-encoded string from CDNMedia.aes_key.
    """
    key_bytes = None
    if aes_key is not None and aes_key != "":
        try:
            if isinstance(aes_key, bytes):
                if len(aes_key) != 16:
                    raise ValueError("aes_key bytes must be 16 bytes")
                key_bytes = aes_key
            else:
                key_bytes = wx_crypto.parse_aes_key(str(aes_key))
        except Exception as exc:
            return {"ok": False, "description": "invalid aes_key: %s" % exc}

    url = (full_url or "").strip()
    if not url:
        if not encrypted_query_param:
            return {"ok": False, "description": "missing full_url and encrypted_query_param"}
        url = build_cdn_download_url(encrypted_query_param, cdn_base_url)

    req = urllib.request.Request(url, method="GET")
    # Allow up to +32 bytes for AES-128-ECB PKCS7 padding over max_bytes.
    wire_limit = (max_bytes + 32) if max_bytes else 0
    chunks = []
    total = 0
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=http_timeout
        ) as resp:
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                total += len(buf)
                if wire_limit and total > wire_limit:
                    return {
                        "ok": False,
                        "error_code": 413,
                        "description": "file too large (> %d byte limit)" % max_bytes,
                    }
                chunks.append(buf)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error_code": exc.code,
                "description": "CDN download HTTP %d: %s" % (exc.code, exc.reason)}
    except Exception as exc:
        return {"ok": False, "description": "CDN download failed: %s" % str(exc)[:200]}

    raw_bytes = b"".join(chunks)
    if key_bytes is not None:
        try:
            plaintext = wx_crypto.decrypt_aes_ecb(raw_bytes, key_bytes)
        except Exception as exc:
            return {"ok": False, "description": "AES decrypt failed: %s" % exc}
    else:
        plaintext = raw_bytes

    if max_bytes and len(plaintext) > max_bytes:
        return {
            "ok": False,
            "error_code": 413,
            "description": "file too large (%d bytes > %d byte limit)" % (len(plaintext), max_bytes),
        }

    ext_hint = sniff_extension(plaintext, default_ext=default_ext)
    if out_path:
        target = os.path.abspath(os.path.expanduser(out_path))
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
    else:
        base_dir = dest_dir or os.path.join(
            os.environ.get("WX_RELAY_DIR", os.path.expanduser("~/workspace/weixin-relay")),
            "media",
        )
        base_dir = os.path.abspath(os.path.expanduser(base_dir))
        os.makedirs(base_dir, exist_ok=True)
        safe = sanitize_filename(filename or "media", fallback="media", ext_hint=ext_hint)
        target = os.path.join(base_dir, safe)

    tmp = target + ".tmp." + str(os.getpid())
    try:
        with open(tmp, "wb") as fh:
            fh.write(plaintext)
        os.replace(tmp, target)
    except Exception as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return {"ok": False, "description": "write failed: %s" % exc}

    return {
        "ok": True,
        "result": {
            "local_path": target,
            "file_size": len(plaintext),
        },
    }


def upload_media_to_cdn(file_path: str, to_user_id: str, media_type: int,
                        base_url: str = None, cdn_base_url: str = None,
                        http_timeout: float = 120.0) -> dict:
    """Encrypt local file with AES-128-ECB, request upload URL, upload to CDN."""
    path = os.path.abspath(os.path.expanduser(file_path))
    if not os.path.isfile(path):
        return {"ok": False, "description": "file not found: %s" % file_path}
    with open(path, "rb") as fh:
        plaintext = fh.read()
    rawsize = len(plaintext)
    rawfilemd5 = hashlib.md5(plaintext).hexdigest()
    filesize = wx_crypto.aes_ecb_padded_size(rawsize)
    filekey = os.urandom(16).hex()
    aeskey_bytes = os.urandom(16)
    aeskey_hex = aeskey_bytes.hex()

    up_resp = post_api(
        "ilink/bot/getuploadurl",
        {
            "filekey": filekey,
            "media_type": int(media_type),
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": True,
            "aeskey": aeskey_hex,
        },
        base_url=base_url,
        http_timeout=20.0,
    )
    if not is_api_ok(up_resp):
        return {"ok": False, "description": "getuploadurl failed: %s" % (up_resp.get("errmsg") or up_resp)}
    upload_full_url = (up_resp.get("upload_full_url") or "").strip()
    upload_param = (up_resp.get("upload_param") or "").strip()
    if upload_full_url:
        cdn_url = upload_full_url
    elif upload_param:
        cdn_url = build_cdn_upload_url(upload_param, filekey, cdn_base_url)
    else:
        return {"ok": False, "description": "getuploadurl returned no upload URL"}

    ciphertext = wx_crypto.encrypt_aes_ecb(plaintext, aeskey_bytes)
    last_err = ""
    download_param = None
    for attempt in range(1, 4):
        req = urllib.request.Request(
            cdn_url,
            data=ciphertext,
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                req, timeout=http_timeout
            ) as resp:
                download_param = resp.headers.get("x-encrypted-param")
                if not download_param:
                    last_err = "CDN upload response missing x-encrypted-param"
                    continue
                break
        except urllib.error.HTTPError as exc:
            err_hdr = exc.headers.get("x-error-message") if exc.headers else ""
            last_err = "CDN upload HTTP %d: %s" % (exc.code, err_hdr or exc.reason)
            if 400 <= exc.code < 500:
                return {"ok": False, "error_code": exc.code, "description": last_err}
        except Exception as exc:
            last_err = "CDN upload error: %s" % str(exc)[:200]
        if attempt < 3:
            time.sleep(1.0 * attempt)

    if not download_param:
        return {"ok": False, "description": last_err or "CDN upload failed"}

    # Matches @tencent-weixin/openclaw-weixin send.ts:
    # media.aes_key = Buffer.from(aeskey_hex).toString("base64")
    aes_key_b64 = base64.b64encode(aeskey_hex.encode("ascii")).decode("ascii")
    return {
        "ok": True,
        "result": {
            "filekey": filekey,
            "download_param": download_param,
            "aes_key_b64": aes_key_b64,
            "rawsize": rawsize,
            "filesize_ciphertext": filesize,
            "file_name": os.path.basename(path),
        },
    }


def upload_and_send_media(to_user_id: str, file_path: str,
                          media_kind: str = "auto", caption: str = "",
                          context_token: str = None, base_url: str = None,
                          cdn_base_url: str = None) -> dict:
    """Upload a local image/video/file to CDN and send via sendmessage."""
    kind = (media_kind or "auto").lower()
    if kind == "auto":
        mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        if mime.startswith("image/"):
            kind = "image"
        elif mime.startswith("video/"):
            kind = "video"
        else:
            kind = "file"

    if kind == "image":
        up_type = UPLOAD_IMAGE
    elif kind == "video":
        up_type = UPLOAD_VIDEO
    else:
        up_type = UPLOAD_FILE
        kind = "file"

    up = upload_media_to_cdn(
        file_path, to_user_id, up_type,
        base_url=base_url, cdn_base_url=cdn_base_url,
    )
    if not up.get("ok"):
        return up
    info = up["result"]

    if (caption or "").strip():
        cap_res = send_text(
            to_user_id, caption, context_token=context_token, base_url=base_url
        )
        if not cap_res.get("ok"):
            return cap_res

    media_ref = {
        "encrypt_query_param": info["download_param"],
        "aes_key": info["aes_key_b64"],
        "encrypt_type": 1,
    }
    if kind == "image":
        item = {
            "type": ITEM_IMAGE,
            "image_item": {
                "media": media_ref,
                "mid_size": info["filesize_ciphertext"],
            },
        }
    elif kind == "video":
        item = {
            "type": ITEM_VIDEO,
            "video_item": {
                "media": media_ref,
                "video_size": info["filesize_ciphertext"],
            },
        }
    else:
        item = {
            "type": ITEM_FILE,
            "file_item": {
                "media": media_ref,
                "file_name": info["file_name"],
                "len": str(info["rawsize"]),
            },
        }

    return send_message_item(
        to_user_id, item, context_token=context_token, base_url=base_url
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="WeChat ClawBot (iLink) helper")
    parser.add_argument("--base-url", default=None, help="override iLink API base URL")
    parser.add_argument("--cdn-url", default=None, help="override WeChat CDN base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ping", help="verify credentials via notifyStart and mark bot online")

    p_upd = sub.add_parser("get-updates")
    p_upd.add_argument("--buf", default="")
    p_upd.add_argument("--timeout-ms", type=int, default=35000)

    p_txt = sub.add_parser("send-text")
    p_txt.add_argument("--to", required=True)
    p_txt.add_argument("--text", required=True)
    p_txt.add_argument("--context-token", default=None)
    p_txt.add_argument("--no-filter-md", action="store_true")

    p_img = sub.add_parser("send-image")
    p_img.add_argument("--to", required=True)
    p_img.add_argument("--image", "--file", dest="image", required=True)
    p_img.add_argument("--caption", default="")
    p_img.add_argument("--context-token", default=None)

    p_file = sub.add_parser("send-file")
    p_file.add_argument("--to", required=True)
    p_file.add_argument("--file", "--document", dest="file", required=True)
    p_file.add_argument("--caption", default="")
    p_file.add_argument("--context-token", default=None)

    p_vid = sub.add_parser("send-video")
    p_vid.add_argument("--to", required=True)
    p_vid.add_argument("--video", "--file", dest="video", required=True)
    p_vid.add_argument("--caption", default="")
    p_vid.add_argument("--context-token", default=None)

    p_cfg = sub.add_parser("get-config")
    p_cfg.add_argument("--to", required=True)
    p_cfg.add_argument("--context-token", default=None)

    p_typ = sub.add_parser("send-typing")
    p_typ.add_argument("--to", required=True)
    p_typ.add_argument("--ticket", required=True)
    p_typ.add_argument("--status", type=int, default=TYPING_START)

    p_dl = sub.add_parser("download-media")
    p_dl.add_argument("--full-url", default="")
    p_dl.add_argument("--encrypt-param", default="")
    p_dl.add_argument("--aes-key", default="")
    p_dl.add_argument("--aes-hex", default="")
    p_dl.add_argument("--dir", dest="dest_dir", default=None)
    p_dl.add_argument("--name", default=None)
    p_dl.add_argument("--out", default=None)
    p_dl.add_argument("--max-mb", type=float, default=50.0)

    sub.add_parser("notify-start")
    sub.add_parser("notify-stop")

    args = parser.parse_args()
    if args.cmd == "ping":
        # Strict non-long-poll check: notifyStart verifies auth + reachability
        # immediately (never masks timeouts as ok) and tells WeChat we are online.
        res = notify_start(base_url=args.base_url)
        raw = res.get("raw") if isinstance(res.get("raw"), dict) else {}
        ok = bool(res.get("ok"))
        out = {
            "ok": ok,
            "stale_token": bool(res.get("stale_token")),
            "ret": raw.get("ret", 0),
            "errcode": raw.get("errcode", 0),
            "errmsg": raw.get("errmsg", ""),
            "base_url": _base_url(args.base_url),
        }
        if raw.get("http_status") is not None:
            out["http_status"] = raw["http_status"]
        print(json.dumps(out, ensure_ascii=False))
        return 0 if ok else 1
    if args.cmd == "get-updates":
        resp = get_updates(args.buf, timeout_ms=args.timeout_ms, base_url=args.base_url)
        print(json.dumps(resp, ensure_ascii=False))
        return 0 if is_api_ok(resp) else 1
    if args.cmd == "send-text":
        res = send_text(
            args.to, args.text, context_token=args.context_token,
            base_url=args.base_url, filter_md=not args.no_filter_md,
        )
    elif args.cmd == "send-image":
        res = upload_and_send_media(
            args.to, args.image, media_kind="image", caption=args.caption,
            context_token=args.context_token, base_url=args.base_url,
            cdn_base_url=args.cdn_url,
        )
    elif args.cmd == "send-file":
        res = upload_and_send_media(
            args.to, args.file, media_kind="file", caption=args.caption,
            context_token=args.context_token, base_url=args.base_url,
            cdn_base_url=args.cdn_url,
        )
    elif args.cmd == "send-video":
        res = upload_and_send_media(
            args.to, args.video, media_kind="video", caption=args.caption,
            context_token=args.context_token, base_url=args.base_url,
            cdn_base_url=args.cdn_url,
        )
    elif args.cmd == "get-config":
        res = get_config(args.to, context_token=args.context_token, base_url=args.base_url)
    elif args.cmd == "send-typing":
        res = send_typing(args.to, args.ticket, status=args.status, base_url=args.base_url)
    elif args.cmd == "download-media":
        aes = bytes.fromhex(args.aes_hex) if args.aes_hex else (args.aes_key or None)
        max_b = int(args.max_mb * 1024 * 1024) if args.max_mb > 0 else 0
        res = download_cdn_media(
            encrypted_query_param=args.encrypt_param,
            aes_key=aes,
            full_url=args.full_url,
            cdn_base_url=args.cdn_url,
            dest_dir=args.dest_dir,
            filename=args.name,
            out_path=args.out,
            max_bytes=max_b,
        )
    elif args.cmd == "notify-start":
        res = notify_start(base_url=args.base_url)
    elif args.cmd == "notify-stop":
        res = notify_stop(base_url=args.base_url)
    else:  # pragma: no cover
        return 2

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
