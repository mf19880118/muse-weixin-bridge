#!/usr/bin/env python3
"""Offline unit & end-to-end tests for muse-weixin-bridge.

Zero network and zero Muse runtime required. Run from anywhere:
    python3 tests/test_weixin_bridge.py
"""
import base64
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONN_BIN = os.path.join(ROOT, "connector", "bin")
RELAY_DIR = os.path.join(ROOT, "relay")
TOOLS_DIR = os.path.join(ROOT, "tools")

OWNER = "owner_wx_001@im.wechat"
STRANGER = "stranger_wx_999@im.wechat"


def load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_relay(name: str, config: dict, filename: str = "fetch.py"):
    """Load a relay script against an isolated temp directory with a stub wx module."""
    base = tempfile.mkdtemp(prefix="wxtest-")
    stub = os.path.join(base, "stub")
    os.makedirs(stub)
    # Copy real wx_crypto so relay can use real AES key parsing in tests.
    with open(os.path.join(CONN_BIN, "wx_crypto.py"), "r", encoding="utf-8") as src:
        with open(os.path.join(stub, "wx_crypto.py"), "w", encoding="utf-8") as dst:
            dst.write(src.read())
    with open(os.path.join(stub, "wx.py"), "w", encoding="utf-8") as fh:
        fh.write(
            "import os\n"
            "DEFAULT_BASE_URL = 'https://ilinkai.weixin.qq.com'\n"
            "DEFAULT_CDN_BASE_URL = 'https://novac2c.cdn.weixin.qq.com/c2c'\n"
            "STALE_TOKEN_ERRCODE = -14\n"
            "MSG_TYPE_USER = 1\nMSG_TYPE_BOT = 2\n"
            "ITEM_TEXT = 1\nITEM_IMAGE = 2\nITEM_VOICE = 3\nITEM_FILE = 4\nITEM_VIDEO = 5\n"
            "TYPING_START = 1\nTYPING_CANCEL = 2\n"
            "CALLS = []\nUPDATES = []\nDOWNLOADS = []\nFAIL = set()\n"
            "def is_api_ok(r):\n"
            "    return isinstance(r, dict) and r.get('ret', 0) in (0, None) and r.get('errcode', 0) in (0, None)\n"
            "def is_stale_token(r):\n"
            "    return isinstance(r, dict) and (r.get('errcode') == -14 or r.get('ret') == -14)\n"
            "def filter_markdown(t):\n"
            "    return (t or '').replace('##### ', '')\n"
            "def get_updates(buf='', timeout_ms=35000, base_url=None):\n"
            "    CALLS.append(('get_updates', buf, timeout_ms))\n"
            "    if UPDATES:\n"
            "        return UPDATES.pop(0)\n"
            "    return {'ret': 0, 'msgs': [], 'get_updates_buf': buf}\n"
            "def send_text(to, text, context_token=None, base_url=None, filter_md=True):\n"
            "    CALLS.append(('send_text', to, text, context_token))\n"
            "    if 'send_text' in FAIL:\n"
            "        return {'ok': False, 'description': 'send boom'}\n"
            "    return {'ok': True, 'message_id': 'srv_%d' % len(CALLS)}\n"
            "def upload_and_send_media(to, file_path, media_kind='auto', caption='',\n"
            "                          context_token=None, base_url=None, cdn_base_url=None):\n"
            "    CALLS.append(('send_media', to, file_path, media_kind, caption, context_token))\n"
            "    if 'send_media' in FAIL:\n"
            "        return {'ok': False, 'description': 'upload boom'}\n"
            "    return {'ok': True, 'message_id': 'media_%d' % len(CALLS)}\n"
            "def get_config(uid, context_token=None, base_url=None):\n"
            "    CALLS.append(('get_config', uid, context_token))\n"
            "    return {'ok': True, 'typing_ticket': 'TKT_123'}\n"
            "def send_typing(uid, ticket, status=1, base_url=None):\n"
            "    CALLS.append(('send_typing', uid, ticket, status))\n"
            "    return {'ok': True}\n"
            "def notify_start(base_url=None):\n"
            "    CALLS.append(('notify_start', base_url))\n"
            "    if 'notify_start_stale' in FAIL:\n"
            "        return {'ok': False, 'stale_token': True, 'raw': {'errcode': -14, 'errmsg': 'session timeout'}}\n"
            "    if 'notify_start' in FAIL:\n"
            "        return {'ok': False, 'stale_token': False, 'raw': {'ret': -1, 'errmsg': 'net boom'}}\n"
            "    return {'ok': True, 'stale_token': False, 'raw': {'ret': 0}}\n"
            "def download_cdn_media(encrypted_query_param='', aes_key=None, full_url='',\n"
            "                       cdn_base_url=None, dest_dir=None, filename=None,\n"
            "                       out_path=None, default_ext='', max_bytes=50*1024*1024,\n"
            "                       http_timeout=120.0):\n"
            "    DOWNLOADS.append((encrypted_query_param, full_url, filename, aes_key))\n"
            "    if 'download' in FAIL:\n"
            "        return {'ok': False, 'description': 'cdn boom'}\n"
            "    os.makedirs(dest_dir, exist_ok=True)\n"
            "    path = os.path.join(dest_dir, filename or ('blob' + default_ext))\n"
            "    with open(path, 'wb') as out:\n"
            "        out.write(b'DECRYPTED_DATA')\n"
            "    return {'ok': True, 'result': {'local_path': path, 'file_size': 14}}\n"
        )
    with open(os.path.join(base, "local.json"), "w", encoding="utf-8") as fh:
        json.dump(config, fh)
    for var in ("WX_OWNER_IDS", "WX_BASE_URL", "WX_CDN_BASE_URL",
                "WX_AUTO_DOWNLOAD_MEDIA", "WX_BOT_TOKEN"):
        os.environ.pop(var, None)
    os.environ["WX_RELAY_DIR"] = base
    os.environ["WX_CONNECTOR_BIN"] = stub
    for modname in ("wx", "wx_crypto", "fetch"):
        sys.modules.pop(modname, None)
    mod = load_module(name, os.path.join(RELAY_DIR, filename))
    fetch = mod if filename == "fetch.py" else mod.F
    fetch.spawned = []
    fetch.signal_typing = lambda r: fetch.spawned.append(("typing", r["message_id"]))
    fetch.signal_watchdog = lambda r: fetch.spawned.append(("watchdog", r["message_id"]))
    return mod


def wx_msg(mid, items, from_user=OWNER, ctx_token="CTX_TOK_1",
           msg_type=1, ts_ms=None, seq=1):
    return {
        "message_id": str(mid),
        "seq": seq,
        "from_user_id": from_user,
        "create_time_ms": ts_ms if ts_ms is not None else int(time.time() * 1000),
        "message_type": msg_type,
        "context_token": ctx_token,
        "item_list": items,
    }


BASE_CFG = {"owner_ids": [OWNER], "bot_name": "Assistant"}


class WxCryptoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.C = load_module("wx_crypto_test", os.path.join(CONN_BIN, "wx_crypto.py"))

    def test_fips197_aes128_block_vector(self):
        # NIST FIPS-197 Appendix B test vector
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        pt = bytes.fromhex("3243f6a8885a308d313198a2e0370734")
        expected_ct = bytes.fromhex("3925841d02dc09fbdc118597196a0b32")
        rks = self.C._expand_key_128(key)
        self.assertEqual(self.C._encrypt_block(pt, rks), expected_ct)
        self.assertEqual(self.C._decrypt_block(expected_ct, rks), pt)

    def test_pure_python_matches_fast_backend_roundtrip(self):
        key = bytes.fromhex("00112233445566778899aabbccddeeff")
        for size in (0, 1, 15, 16, 17, 63, 257):
            pt = os.urandom(size)
            ct_fast = self.C.encrypt_aes_ecb(pt, key)
            ct_pure = self.C.encrypt_aes_ecb_pure(pt, key)
            self.assertEqual(ct_fast, ct_pure)
            self.assertEqual(len(ct_fast), self.C.aes_ecb_padded_size(size))
            self.assertEqual(self.C.decrypt_aes_ecb(ct_fast, key), pt)
            self.assertEqual(self.C.decrypt_aes_ecb_pure(ct_fast, key), pt)

    def test_parse_aes_key_both_formats_and_image_priority(self):
        raw = bytes.fromhex("0123456789abcdef0123456789abcdef")
        b64_raw = base64.b64encode(raw).decode("ascii")
        b64_hex = base64.b64encode(raw.hex().encode("ascii")).decode("ascii")
        self.assertEqual(self.C.parse_aes_key(b64_raw), raw)
        self.assertEqual(self.C.parse_aes_key(b64_hex), raw)
        with self.assertRaises(ValueError):
            self.C.parse_aes_key(base64.b64encode(b"short").decode("ascii"))

        alt = bytes.fromhex("fedcba9876543210fedcba9876543210")
        img = {"aeskey": alt.hex(), "media": {"aes_key": b64_raw}}
        self.assertEqual(self.C.parse_image_aes_key(img), alt)
        self.assertEqual(self.C.parse_image_aes_key({"media": {"aes_key": b64_raw}}), raw)
        self.assertIsNone(self.C.parse_image_aes_key({}))


class WxConnectorTests(unittest.TestCase):
    def load_real_wx(self, surrogate="hsurr:wx:secret999"):
        dc = types.ModuleType("dynamic_credentials")
        dc.dynamic_credential_entry = lambda cred: {"surrogate": surrogate}
        sys.modules["dynamic_credentials"] = dc
        os.environ.pop("WX_BOT_TOKEN", None)
        if CONN_BIN not in sys.path:
            sys.path.insert(0, CONN_BIN)
        sys.modules.pop("wx_crypto", None)
        return load_module("real_wx_test", os.path.join(CONN_BIN, "wx.py"))

    def test_headers_base_info_and_surrogate_scrubbing(self):
        W = self.load_real_wx(surrogate="hsurr:wx:topsecret")
        seen = []

        class FakeResp:
            def __init__(self, payload):
                self._b = payload
            def read(self):
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class FakeOpener:
            def open(self, req, timeout=None):
                seen.append((req.full_url, dict(req.header_items()), json.loads(req.data.decode("utf-8"))))
                return FakeResp(b'{"ret":0,"msgs":[],"get_updates_buf":"BUF_1"}')

        orig = W.urllib.request.build_opener
        W.urllib.request.build_opener = lambda *a: FakeOpener()
        try:
            resp = W.get_updates("BUF_0", timeout_ms=10000)
        finally:
            W.urllib.request.build_opener = orig
        self.assertEqual(resp["get_updates_buf"], "BUF_1")
        url, hdrs, body = seen[0]
        self.assertEqual(url, "https://ilinkai.weixin.qq.com/ilink/bot/getupdates")
        hdrs_low = {k.lower(): v for k, v in hdrs.items()}
        self.assertEqual(hdrs_low["authorization"], "Bearer hsurr:wx:topsecret")
        self.assertEqual(hdrs_low["authorizationtype"], "ilink_bot_token")
        self.assertEqual(hdrs_low["ilink-app-id"], "bot")
        self.assertEqual(hdrs_low["ilink-app-clientversion"], "132106")
        self.assertTrue(base64.b64decode(hdrs_low["x-wechat-uin"]).decode("ascii").isdigit())
        self.assertEqual(body["base_info"]["bot_agent"], "OpenClaw")

        # Network error containing surrogate must be scrubbed.
        class BoomOpener:
            def open(self, req, timeout=None):
                raise RuntimeError("boom with hsurr:wx:topsecret inside")
        W.urllib.request.build_opener = lambda *a: BoomOpener()
        try:
            err = W.post_api("ilink/bot/getconfig", {})
        finally:
            W.urllib.request.build_opener = orig
        self.assertNotIn("hsurr:wx:topsecret", err["errmsg"])
        self.assertIn("<redacted>", err["errmsg"])

    def test_ping_uses_notify_start_and_local_base_url_fallback(self):
        W = self.load_real_wx(surrogate="hsurr:wx:pingtok")
        tmp = tempfile.mkdtemp(prefix="wxping-")
        with open(os.path.join(tmp, "local.json"), "w", encoding="utf-8") as fh:
            json.dump({"base_url": "https://sh.ilinkai.weixin.qq.com"}, fh)
        old_relay = os.environ.get("WX_RELAY_DIR")
        old_base = os.environ.pop("WX_BASE_URL", None)
        os.environ["WX_RELAY_DIR"] = tmp
        seen_urls = []

        class OkResp:
            def read(self):
                return b'{"ret":0}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class OkOpener:
            def open(self, req, timeout=None):
                seen_urls.append(req.full_url)
                return OkResp()

        class TimeoutOpener:
            def open(self, req, timeout=None):
                raise TimeoutError("timed out")

        orig_opener = W.urllib.request.build_opener
        old_argv = sys.argv
        try:
            W.urllib.request.build_opener = lambda *a: OkOpener()
            sys.argv = ["wx.py", "ping"]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = W.main()
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["ok"])
            self.assertFalse(out["stale_token"])
            self.assertEqual(out["base_url"], "https://sh.ilinkai.weixin.qq.com")
            self.assertEqual(seen_urls[0], "https://sh.ilinkai.weixin.qq.com/ilink/bot/msg/notifystart")

            # Timeout on ping MUST fail (never false-positive ok: true)
            W.urllib.request.build_opener = lambda *a: TimeoutOpener()
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = W.main()
            self.assertEqual(rc2, 1)
            out2 = json.loads(buf2.getvalue())
            self.assertFalse(out2["ok"])
            self.assertIn("timed out", out2["errmsg"])
        finally:
            W.urllib.request.build_opener = orig_opener
            sys.argv = old_argv
            if old_relay is None:
                os.environ.pop("WX_RELAY_DIR", None)
            else:
                os.environ["WX_RELAY_DIR"] = old_relay
            if old_base is not None:
                os.environ["WX_BASE_URL"] = old_base

    def test_markdown_filter_and_filename_safety(self):
        W = self.load_real_wx()
        md = "##### 小标题\n**加粗** *中文斜体* *english* ![图](https://x/a.png)\n```py\n*保留*\n```"
        out = W.filter_markdown(md)
        self.assertNotIn("##### ", out)
        self.assertIn("**加粗**", out)
        self.assertIn("中文斜体", out)
        self.assertNotIn("*中文斜体*", out)
        self.assertIn("*english*", out)
        self.assertNotIn("![图]", out)
        self.assertIn("*保留*", out)

        self.assertEqual(W.sanitize_filename("../../etc/passwd"), "passwd")
        long_cn = "中文长文件名报价表" * 25 + ".xlsx"
        safe = W.sanitize_filename(long_cn, max_bytes=180)
        self.assertTrue(safe.endswith(".xlsx"))
        self.assertLessEqual(len(safe.encode("utf-8")), 180)

    def test_cdn_download_decrypt_and_upload_send_media(self):
        W = self.load_real_wx()
        C = W.wx_crypto
        key = bytes.fromhex("11223344556677889900aabbccddeeff")
        fake_png = b"\x89PNG\r\n\x1a\n" + b"FAKE_PNG_BODY_BYTES"
        encrypted_png = C.encrypt_aes_ecb(fake_png, key)

        class BinResp:
            def __init__(self, payload, headers=None):
                self._bio = io.BytesIO(payload)
                self.headers = headers or {}
            def read(self, n=-1):
                return self._bio.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        # Test download + decrypt + magic-byte PNG sniffing
        class DlOpener:
            def open(self, req, timeout=None):
                return BinResp(encrypted_png)

        orig = W.urllib.request.build_opener
        W.urllib.request.build_opener = lambda *a: DlOpener()
        tmp = tempfile.mkdtemp(prefix="wxdl-")
        try:
            dl = W.download_cdn_media(
                full_url="https://novac2c.cdn.weixin.qq.com/c2c/download?p=1",
                aes_key=base64.b64encode(key.hex().encode("ascii")).decode("ascii"),
                dest_dir=tmp,
                filename="photo",
            )
        finally:
            W.urllib.request.build_opener = orig
        self.assertTrue(dl["ok"])
        self.assertTrue(dl["result"]["local_path"].endswith(".png"))
        with open(dl["result"]["local_path"], "rb") as fh:
            self.assertEqual(fh.read(), fake_png)

        # Test upload_and_send_media (file attachment + caption)
        up_file = os.path.join(tmp, "report.xlsx")
        with open(up_file, "wb") as fh:
            fh.write(b"PK_EXCEL_DATA_12345")
        sent_bodies = []
        uploaded_cipher = []

        class UpOpener:
            def open(self, req, timeout=None):
                if req.full_url.endswith("/getuploadurl"):
                    sent_bodies.append(("getuploadurl", json.loads(req.data.decode("utf-8"))))
                    return BinResp(json.dumps({
                        "ret": 0,
                        "upload_full_url": "https://novac2c.cdn.weixin.qq.com/c2c/upload?u=1",
                    }).encode("utf-8"))
                if "/c2c/upload" in req.full_url:
                    uploaded_cipher.append(req.data)
                    return BinResp(b"", headers={"x-encrypted-param": "DL_PARAM_XYZ"})
                if req.full_url.endswith("/sendmessage"):
                    sent_bodies.append(("sendmessage", json.loads(req.data.decode("utf-8"))))
                    return BinResp(b'{"ret":0,"message_id":"9001"}')
                raise AssertionError("unexpected url " + req.full_url)

        W.urllib.request.build_opener = lambda *a: UpOpener()
        try:
            res = W.upload_and_send_media(
                OWNER, up_file, media_kind="file", caption="请查收表格",
                context_token="CTX_A",
            )
        finally:
            W.urllib.request.build_opener = orig

        self.assertTrue(res["ok"])
        self.assertEqual(res["message_id"], "9001")
        up_req = sent_bodies[0][1]
        self.assertEqual(up_req["media_type"], W.UPLOAD_FILE)
        self.assertTrue(up_req["no_need_thumb"])
        # Verify uploaded ciphertext decrypts back to original bytes using aeskey from getuploadurl
        aes_hex = up_req["aeskey"]
        self.assertEqual(C.decrypt_aes_ecb(uploaded_cipher[0], bytes.fromhex(aes_hex)),
                         b"PK_EXCEL_DATA_12345")
        # Caption sent first, then FILE item with base64(hex_string) aes_key!
        self.assertEqual(sent_bodies[1][1]["msg"]["item_list"][0]["type"], W.ITEM_TEXT)
        file_msg = sent_bodies[2][1]["msg"]
        self.assertEqual(file_msg["context_token"], "CTX_A")
        fitem = file_msg["item_list"][0]["file_item"]
        self.assertEqual(fitem["file_name"], "report.xlsx")
        self.assertEqual(fitem["len"], str(len(b"PK_EXCEL_DATA_12345")))
        self.assertEqual(
            base64.b64decode(fitem["media"]["aes_key"]).decode("ascii"),
            aes_hex,
        )


class RelayEndToEndTests(unittest.TestCase):
    def run_cmd(self, fn, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fn(*args)
        return rc, buf.getvalue().splitlines()

    def test_fetch_owner_filter_dedup_media_and_quote_resolution(self):
        F = load_relay("wx_fetch_e2e", BASE_CFG)
        key_hex = "0123456789abcdef0123456789abcdef"
        key_b64 = base64.b64encode(key_hex.encode("ascii")).decode("ascii")

        batch1 = [
            wx_msg("1001", [{"type": 1, "text_item": {"text": "陌生人消息"}}], from_user=STRANGER),
            wx_msg("1002", [{"type": 1, "text_item": {"text": "机器人回声"}}], msg_type=2),
            wx_msg("1003", [{
                "type": 4,
                "file_item": {
                    "file_name": "示例报价单.xlsx",
                    "len": "1024",
                    "media": {"encrypt_query_param": "EP_DOC", "aes_key": key_b64},
                },
            }], ctx_token="CTX_1"),
            wx_msg("1004", [{
                "type": 3,
                "voice_item": {
                    "playtime": 4500,
                    "text": "帮我看一下这份报价单",
                    "media": {"encrypt_query_param": "EP_VO", "aes_key": key_b64},
                },
            }], ctx_token="CTX_2"),
        ]
        F.wx.UPDATES.append({"ret": 0, "msgs": batch1, "get_updates_buf": "BUF_1"})
        rc, out = self.run_cmd(F.main)
        self.assertEqual(rc, 0)
        self.assertEqual(out[0], "RELEVANT 2")
        m1 = json.loads(out[1])
        m2 = json.loads(out[2])
        self.assertEqual(m1["message_id"], "1003")
        self.assertTrue(os.path.isfile(m1["media"][0]["local_path"]))
        self.assertTrue(m1["media"][0]["local_path"].endswith("示例报价单.xlsx"))
        # Voice message gets built-in transcript + downloaded file
        self.assertEqual(m2["text"], "帮我看一下这份报价单")
        self.assertEqual(m2["voice_transcript"], "帮我看一下这份报价单")
        self.assertTrue(os.path.isfile(m2["media"][0]["local_path"]))
        # Same-batch delta context: m2 sees m1 in context
        self.assertEqual(m2["context"][0]["media"][0]["local_path"],
                         m1["media"][0]["local_path"])
        # Latest context_token persisted, stranger logged to dropped.log
        self.assertEqual(F.get_context_token(OWNER), "CTX_2")
        self.assertEqual(F.load_state()["get_updates_buf"], "BUF_1")
        with open(F.DROPPED, encoding="utf-8") as fh:
            self.assertEqual(len(fh.readlines()), 1)

        # Next poll: svr_id-only quote referencing 1003 resolves media from queue!
        # Plus duplicate 1004 must be ignored.
        batch2 = [
            wx_msg("1004", [{"type": 1, "text_item": {"text": "重复"}}], ctx_token="CTX_2"),
            wx_msg("1005", [{
                "type": 1,
                "text_item": {"text": "核对这个文件里第一行"},
                "ref_msg": {"svr_id": "1003"},
            }], ctx_token="CTX_3"),
        ]
        F.wx.UPDATES.append({"ret": 0, "msgs": batch2, "get_updates_buf": "BUF_2"})
        rc2, out2 = self.run_cmd(F.main)
        self.assertEqual(rc2, 0)
        self.assertEqual(out2[0], "RELEVANT 1")
        m3 = json.loads(out2[1])
        self.assertEqual(m3["reply_to_id"], "1003")
        self.assertEqual(m3["reply_to_media"][0]["local_path"],
                         m1["media"][0]["local_path"])

    def test_oversized_video_downloads_thumbnail_only(self):
        F = load_relay("wx_big_vid", dict(BASE_CFG, media_max_bytes=1024))
        key_b64 = base64.b64encode(b"0" * 16).decode("ascii")
        msg = wx_msg("2001", [{
            "type": 5,
            "video_item": {
                "video_size": 999999,
                "play_length": 30,
                "media": {"encrypt_query_param": "EP_BIG", "aes_key": key_b64},
                "thumb_media": {"encrypt_query_param": "EP_THUMB", "aes_key": key_b64},
            },
        }])
        F.wx.UPDATES.append({"ret": 0, "msgs": [msg], "get_updates_buf": "B1"})
        rc, out = self.run_cmd(F.main)
        self.assertEqual(rc, 0)
        m = json.loads(out[1])["media"][0]
        self.assertNotIn("local_path", m)
        self.assertIn("too large", m["download_error"])
        self.assertTrue(os.path.isfile(m["thumbnail_local_path"]))
        self.assertEqual([d[0] for d in F.wx.DOWNLOADS], ["EP_THUMB"])

    def test_inbox_reply_send_media_close_skip_history_and_stats(self):
        I = load_relay("wx_inbox_e2e", BASE_CFG, filename="inbox.py")
        F = I.F
        F.wx.UPDATES.append({"ret": 0, "msgs": [
            wx_msg("3001", [{"type": 1, "text_item": {"text": "查一下今天报价"}}], ctx_token="CTX_3001"),
            wx_msg("3002", [{"type": 1, "text_item": {"text": "再把报表发我"}}], ctx_token="CTX_3002"),
        ], "get_updates_buf": "B3"})
        self.run_cmd(F.main)

        # Owner DM cannot be skipped.
        rc_skip, out_skip = self.run_cmd(I.cmd_skip, "%s:3001" % OWNER, "不想回")
        self.assertEqual(rc_skip, 2)
        self.assertTrue(out_skip[0].startswith("REFUSED"))

        # Interim reply keeps open and extends claim.
        rc_int, _ = self.run_cmd(I.cmd_reply, "%s:3001" % OWNER, "收到，正在查", True)
        self.assertEqual(rc_int, 0)
        self.assertNotIn("%s:3001" % OWNER, F.load_handled())

        # Final long reply (>2000 chars) chunks, filters markdown, sends with context_token, closes.
        rc_fin, out_fin = self.run_cmd(I.cmd_reply, "%s:3001" % OWNER, "##### 标题\n" + "字" * 2500, False)
        self.assertEqual(rc_fin, 0)
        self.assertTrue(out_fin[0].startswith("DONE"))
        self.assertIn("%s:3001" % OWNER, F.load_handled())
        sent_texts = [c for c in F.wx.CALLS if c[0] == "send_text"]
        self.assertEqual(len(sent_texts), 3)  # 1 interim + 2 final chunks
        self.assertEqual(sent_texts[-1][3], "CTX_3001")
        self.assertNotIn("##### ", sent_texts[1][2])

        # send-media --close sends file with CTX_3002 and closes key 3002.
        tmp_doc = os.path.join(F.BASE, "out.xlsx")
        with open(tmp_doc, "wb") as fh:
            fh.write(b"XLSX")
        rc_m, out_m = self.run_cmd(I.cmd_send_media, "%s:3002" % OWNER, tmp_doc, "file", "报价表好了", True, False)
        self.assertEqual(rc_m, 0)
        self.assertTrue(out_m[0].startswith("CLOSED"))
        self.assertIn("%s:3002" % OWNER, F.load_handled())
        self.assertEqual(F.pending_records(), [])

        # Subsequent message gets full bidirectional context including own replies!
        F.wx.UPDATES.append({"ret": 0, "msgs": [
            wx_msg("3003", [{"type": 1, "text_item": {"text": "收到了谢谢"}}], ctx_token="CTX_3003"),
        ], "get_updates_buf": "B4"})
        _, out3 = self.run_cmd(F.main)
        ctx = json.loads(out3[1])["context"]
        self.assertTrue(any(c.get("self") for c in ctx))

        # history & stats commands
        rc_h, out_h = self.run_cmd(I.cmd_history, "", 80, 2000, 65536)
        self.assertEqual(rc_h, 0)
        self.assertTrue(out_h[0].startswith("HISTORY "))
        rc_s, out_s = self.run_cmd(I.cmd_stats, 20)
        self.assertEqual(rc_s, 0)
        self.assertEqual(out_s[0], "STATS 2")
        self.assertTrue(any(line.startswith("FINAL ") for line in out_s))
        self.assertTrue(os.path.isfile(I.TURNS_LOG))

    def test_per_turn_latency_stage_breakdown_and_slow_stats(self):
        I = load_relay("wx_latency_turns", BASE_CFG, filename="inbox.py")
        F = I.F
        now = time.time()
        # Simulate a slow turn: sent 215s ago, pulled 213s ago (pull=2s),
        # dispatched 175s ago (queue=38s), interim at +10s, final now (agent=175s, total=215s).
        key_slow = "%s:9001" % OWNER
        key_fast = "%s:9002" % OWNER
        rec_slow = {
            "key": key_slow,
            "from_user_id": OWNER,
            "message_id": "9001",
            "date": int(now - 215),
            "pulled_at": int(now - 213),
            "text": "帮我出个整机报价",
            "context_token": "CTX_9001",
            "wake": True,
        }
        rec_fast = {
            "key": key_fast,
            "from_user_id": OWNER,
            "message_id": "9002",
            "date": int(now - 35),
            "pulled_at": int(now - 34),
            "text": "查一下 4060 库存",
            "context_token": "CTX_9002",
            "wake": True,
        }
        os.makedirs(F.BASE, exist_ok=True)
        with open(F.QUEUE, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec_slow) + "\n")
            fh.write(json.dumps(rec_fast) + "\n")

        F.record_dispatch([key_slow], now=now - 175, term_id="term-1")
        F.record_dispatch([key_slow], now=now - 90, term_id="term-1")  # redelivery count=2
        F.record_dispatch([key_fast], now=now - 30, term_id="term-1")

        # Interim receipt (fast) + mid-turn image without --close + final slow text reply
        I.log_latency(key_slow, dict(rec_slow, date=int(now - 12), pulled_at=int(now - 10)),
                      interim=True, via="text")
        tmp_img = os.path.join(F.BASE, "quote.png")
        with open(tmp_img, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        rc_m, _ = self.run_cmd(I.cmd_send_media, key_slow, tmp_img, "image", "", False, False)
        self.assertEqual(rc_m, 0)
        rc_r, _ = self.run_cmd(
            I.cmd_reply, key_slow, "最终报价已发", False, True,
            {"ssh": 5.6, "render": 2.1}, "quote-slow",
        )
        self.assertEqual(rc_r, 0)

        rc_f, _ = self.run_cmd(I.cmd_reply, key_fast, "4060 还有 3 张", False)
        self.assertEqual(rc_f, 0)

        # Check latency.log fields on final slow entry
        with open(I.LATENCY, "r", encoding="utf-8") as fh:
            entries = [json.loads(line) for line in fh if line.strip()]
        # 4 entries: slow interim, slow mid-turn media, slow final, fast final
        self.assertEqual(len(entries), 4)
        slow_final = entries[2]
        self.assertEqual(slow_final["key"], key_slow)
        self.assertFalse(slow_final["interim"])
        self.assertEqual(slow_final["via"], "text")
        self.assertEqual(slow_final["dispatch_count"], 2)
        self.assertGreaterEqual(slow_final["queue_wait_secs"], 35)
        self.assertGreaterEqual(slow_final["agent_secs"], 170)
        self.assertTrue(slow_final["over_budget"])
        self.assertEqual(slow_final["stages"], {"ssh": 5.6, "render": 2.1})

        # Check human-readable turns.log
        with open(I.TURNS_LOG, "r", encoding="utf-8") as fh:
            turn_lines = fh.read().splitlines()
        self.assertEqual(len(turn_lines), 4)
        self.assertIn("[SLOW>180s]", turn_lines[2])
        self.assertIn("stages=ssh:5.6s,render:2.1s", turn_lines[2])

        # Check stats shows BOTH first and final, flags over_180s=1/2, and --slow-only filters to 1 row
        rc_s, out_s = self.run_cmd(I.cmd_stats, 20, 180, False)
        self.assertEqual(rc_s, 0)
        self.assertEqual(out_s[0], "STATS 2")
        self.assertTrue(any("over_180s=1/2" in line for line in out_s))
        self.assertTrue(any(line.startswith("STAGES(final p50)") for line in out_s))
        self.assertTrue(any(line.startswith("SLOW (>180s) 1") for line in out_s))

        rc_so, out_so = self.run_cmd(I.cmd_stats, 20, 180, True)
        self.assertEqual(rc_so, 0)
        json_rows = [json.loads(line) for line in out_so if line.startswith("{")]
        self.assertEqual(len(json_rows), 1)
        self.assertEqual(json_rows[0]["key"], key_slow)
        self.assertGreater(json_rows[0]["final_total_secs"], 180)
        self.assertLess(json_rows[0]["first_total_secs"], 30)

    def test_same_term_followup_trims_repeated_context(self):
        F = load_relay(
            "wx_ctx_trim",
            dict(BASE_CFG, context_messages=20, followup_context_messages=3,
                 followup_context_max_chars=4096),
        )
        os.makedirs(F.BASE, exist_ok=True)
        now = int(time.time())
        # Populate 12 prior messages in queue.jsonl
        with open(F.QUEUE, "w", encoding="utf-8") as fh:
            for i in range(1, 13):
                fh.write(json.dumps({
                    "kind": "message",
                    "key": "%s:h%d" % (OWNER, i),
                    "from_user_id": OWNER,
                    "chat_id": OWNER,
                    "message_id": "h%d" % i,
                    "date": now - 100 + i,
                    "pulled_at": now - 100 + i,
                    "text": "历史消息 %d" % i,
                    "wake": True,
                }, ensure_ascii=False) + "\n")
        rec1 = {
            "kind": "message", "from_user_id": OWNER, "chat_id": OWNER,
            "message_id": "m1", "text": "第一问", "wake": True,
        }
        rec2 = {
            "kind": "message", "from_user_id": OWNER, "chat_id": OWNER,
            "message_id": "m2", "text": "紧接着第二问", "wake": True,
        }
        # First dispatch in term-A gets full history (12 items)
        d1 = json.loads(F.format_batch([rec1], term_id="term-A")[0])
        self.assertEqual(len(d1["context"]), 12)
        # Follow-up in same term-A is trimmed to compact anchor (3 items)
        d2 = json.loads(F.format_batch([rec2], term_id="term-A")[0])
        self.assertEqual(len(d2["context"]), 3)
        self.assertEqual(d2["context"][-1]["text"], "历史消息 12")
        # New shift term-B restores full history (12 items)
        d3 = json.loads(F.format_batch([rec2], term_id="term-B")[0])
        self.assertEqual(len(d3["context"]), 12)
        # Redelivery always gets full history even within same term
        d4 = json.loads(F.format_batch([rec2], redelivered=True, term_id="term-B")[0])
        self.assertEqual(len(d4["context"]), 12)

    def test_stale_token_guard_and_watch_handover(self):
        W = load_relay("wx_watch_test", BASE_CFG, filename="watch.py")
        F = W.F

        def run_watch(*argv):
            old = sys.argv
            sys.argv = ["watch.py"] + list(argv)
            try:
                return self.run_cmd(W.main)
            finally:
                sys.argv = old

        # Quiet slice refreshes heartbeat and announces notify_start on --new-term
        rc, out = run_watch("--slice", "0", "--new-term")
        self.assertEqual((rc, out), (0, ["NONE"]))
        ws = F.load_watcher_state()
        self.assertGreater(ws.get("beat_at", 0), 0)
        self.assertGreater(ws.get("notified_at", 0), 0)
        ns_calls = [c for c in F.wx.CALLS if c[0] == "notify_start"]
        self.assertEqual(len(ns_calls), 1)

        # Follow-up slice without --new-term within 30m does NOT re-call notify_start
        rc_mid, out_mid = run_watch("--slice", "0")
        self.assertEqual((rc_mid, out_mid), (0, ["NONE"]))
        self.assertEqual(len([c for c in F.wx.CALLS if c[0] == "notify_start"]), 1)

        # errcode=-14 triggers session pause and prints STALE_TOKEN
        F.wx.UPDATES.append({"ret": 0, "errcode": -14, "errmsg": "session timeout"})
        rc2, out2 = run_watch("--slice", "5")
        self.assertEqual(rc2, 1)
        self.assertTrue(out2[0].startswith("STALE_TOKEN"))
        self.assertGreater(F.session_pause_remaining(), 0)

        # Subsequent poll immediately stops without hitting get_updates again
        calls_before = len(F.wx.CALLS)
        rc3, out3 = run_watch("--slice", "5")
        self.assertEqual(rc3, 1)
        self.assertTrue(out3[0].startswith("STALE_TOKEN"))
        self.assertEqual(len(F.wx.CALLS), calls_before)

    def test_prune_old_media(self):
        F = load_relay("wx_prune", dict(BASE_CFG, media_retain_days=7))
        os.makedirs(F.MEDIA_DIR, exist_ok=True)
        old_p = os.path.join(F.MEDIA_DIR, "old.jpg")
        new_p = os.path.join(F.MEDIA_DIR, "new.jpg")
        for p in (old_p, new_p):
            with open(p, "wb") as fh:
                fh.write(b"x")
        old_ts = time.time() - 10 * 86400
        os.utime(old_p, (old_ts, old_ts))
        F.prune_old_media(force=True)
        self.assertFalse(os.path.exists(old_p))
        self.assertTrue(os.path.exists(new_p))


class WxLoginTests(unittest.TestCase):
    def test_qr_login_state_machine_redirect_verifycode_and_confirm(self):
        L = load_module("wx_login_test", os.path.join(TOOLS_DIR, "wx_login.py"))
        polled_hosts = []
        states = [
            {"status": "scaned_but_redirect", "redirect_host": "sh.ilinkai.weixin.qq.com"},
            {"status": "need_verifycode"},
            {"status": "scaned"},
            {
                "status": "confirmed",
                "bot_token": "BOT_TOK_REAL",
                "ilink_bot_id": "bot123@im.bot",
                "ilink_user_id": OWNER,
                "baseurl": "https://sh.ilinkai.weixin.qq.com",
            },
        ]
        orig_fetch = L.fetch_qrcode
        orig_poll = L.poll_qr_status
        orig_show = L.show_qr
        orig_sleep = L.time.sleep
        L.fetch_qrcode = lambda base, bt: {"qrcode": "QR_1", "qrcode_img_content": "https://qr.example/1"}
        def fake_poll(base, qr, verify_code=None):
            polled_hosts.append((base, verify_code))
            return states.pop(0)
        L.poll_qr_status = fake_poll
        L.show_qr = lambda url: None
        L.time.sleep = lambda s: None
        save_p = os.path.join(tempfile.mkdtemp(prefix="wxlogin-"), "cred.json")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                res = L.run_login(save_file=save_p, input_fn=lambda _: "8421")
        finally:
            L.fetch_qrcode = orig_fetch
            L.poll_qr_status = orig_poll
            L.show_qr = orig_show
            L.time.sleep = orig_sleep

        self.assertTrue(res["ok"])
        self.assertEqual(res["bot_token"], "BOT_TOK_REAL")
        self.assertEqual(res["ilink_user_id"], OWNER)
        self.assertEqual(res["base_url"], "https://sh.ilinkai.weixin.qq.com")
        # After scaned_but_redirect, polling switched to redirected host and sent verify code!
        self.assertEqual(polled_hosts[1], ("https://sh.ilinkai.weixin.qq.com", None))
        self.assertEqual(polled_hosts[2], ("https://sh.ilinkai.weixin.qq.com", "8421"))
        self.assertTrue(os.path.isfile(save_p))
        with open(save_p, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["bot_token"], "BOT_TOK_REAL")


class PollerAndSupervisorTests(unittest.TestCase):
    def run_cmd(self, fn, *args, **kwargs):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fn(*args, **kwargs)
        return rc, buf.getvalue().splitlines()

    def test_poller_retries_transient_errors_and_ingests_continuously(self):
        P = load_relay("wx_poller_retry", BASE_CFG, filename="poller.py")
        F = P.F
        calls = {"n": 0}

        def flaky_get_updates(buf="", timeout_ms=35000, base_url=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("temporary reset")
            if calls["n"] == 2:
                return {"ret": -1, "errmsg": "server busy"}
            return {
                "ret": 0,
                "msgs": [wx_msg("5001", [{"type": 1, "text_item": {"text": "在吗"}}], ctx_token="CTX_5001")],
                "get_updates_buf": "BUF_5001",
            }

        F.wx.get_updates = flaky_get_updates
        rc = P.run_poller(
            wait_lock=1.0, max_secs=10, max_errors=5,
            term_id="term-A", notify_start=True, max_polls=1,
            backoff_schedule=(0.01, 0.01, 0.01),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(F.load_state()["get_updates_buf"], "BUF_5001")
        pst = F.load_poller_state()
        self.assertEqual(pst["polls"], 1)
        self.assertEqual(pst["ingested"], 1)
        self.assertEqual(pst["consecutive_errors"], 0)
        self.assertGreater(pst["poll_ok_at"], 0)
        self.assertGreater(pst["notified_at"], 0)
        # Poller ingests into queue without claiming, leaving dispatch to watch.py.
        self.assertEqual(len(F.due_pending()), 1)
        self.assertEqual(F.load_claims(), {})

    def test_poller_stale_token_pauses_immediately(self):
        P = load_relay("wx_poller_stale", BASE_CFG, filename="poller.py")
        F = P.F
        F.wx.UPDATES.append({"ret": 0, "errcode": -14, "errmsg": "session timeout"})
        rc = P.run_poller(
            wait_lock=1.0, max_secs=10, max_errors=5,
            backoff_schedule=(0.01,),
        )
        self.assertEqual(rc, 1)
        self.assertGreater(F.session_pause_remaining(), 0)
        pst = F.load_poller_state()
        self.assertTrue(pst["stale_token"])
        self.assertEqual(len([c for c in F.wx.CALLS if c[0] == "get_updates"]), 1)

    def test_poller_releases_lock_after_max_errors(self):
        P = load_relay("wx_poller_maxerr", BASE_CFG, filename="poller.py")
        F = P.F

        def always_fail(buf="", timeout_ms=35000, base_url=None):
            raise RuntimeError("proxy gone")

        F.wx.get_updates = always_fail
        rc = P.run_poller(
            wait_lock=1.0, max_secs=10, max_errors=3,
            backoff_schedule=(0.01, 0.01, 0.01),
        )
        self.assertEqual(rc, 1)
        self.assertFalse(F.is_lock_held(F.POLLER_LOCK))
        pst = F.load_poller_state()
        self.assertEqual(pst["consecutive_errors"], 3)
        self.assertIn("proxy gone", pst["last_error"])

    def test_watch_inline_retries_transient_error_in_place(self):
        W = load_relay("wx_watch_inline_retry", BASE_CFG, filename="watch.py")
        F = W.F
        W.INLINE_RETRY_BACKOFF = (0.01, 0.01, 0.01)
        calls = {"n": 0}

        def flaky(buf="", timeout_ms=35000, base_url=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                return {"ret": -1, "errmsg": "transient glitch"}
            return {
                "ret": 0,
                "msgs": [wx_msg("6001", [{"type": 1, "text_item": {"text": "恢复了"}}], ctx_token="CTX_6001")],
                "get_updates_buf": "BUF_6001",
            }

        F.wx.get_updates = flaky
        rc, out = self.run_cmd(W.main, ["--slice", "5", "--inline"])
        self.assertEqual(rc, 0)
        self.assertEqual(out[0], "RELEVANT 1")
        self.assertEqual(json.loads(out[1])["message_id"], "6001")
        self.assertEqual(calls["n"], 3)

        # Exceeding max_errors returns ERROR with exit 1
        F.wx.get_updates = lambda buf="", timeout_ms=35000, base_url=None: {
            "ret": -1, "errmsg": "persistent down"
        }
        rc2, out2 = self.run_cmd(W.main, ["--slice", "5", "--inline", "--max-errors", "2"])
        self.assertEqual(rc2, 1)
        self.assertTrue(out2[0].startswith("ERROR persistent down"))

    def test_watch_check_real_flock_zero_blind_spot(self):
        W = load_relay("wx_watch_check", BASE_CFG, filename="watch.py")
        F = W.F
        now = 2_000_000_000

        # No watcher-state at all -> TAKEOVER
        rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
        self.assertEqual(rc, 0)
        self.assertTrue(out[0].startswith("TAKEOVER "))

        # Fresh beat_at (< 1s old) with status="watching" but NO watch.lock held
        # (simulates killed watcher): 0-second blind spot -> immediate TAKEOVER!
        F.beat(new_term=True, now=now, status="watching", pid=99999)
        rc, out = self.run_cmd(W.check_watcher, 2100, now + 1, False)
        self.assertEqual(rc, 0)
        self.assertTrue(out[0].startswith("TAKEOVER "))

        # Real flock held on watch.lock: young term -> SKIP, >= 35m -> HANDOVER
        lock_fh = open(W.LOCK, "a+")
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            F.beat(new_term=True, now=now - 600, status="watching", pid=os.getpid())
            rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
            self.assertEqual(rc, 0)
            self.assertTrue(out[0].startswith("SKIP watch_locked=1"))

            F.beat(new_term=True, now=now - 2200, status="watching", pid=os.getpid())
            rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
            self.assertEqual(rc, 0)
            self.assertTrue(out[0].startswith("HANDOVER watch_locked=1"))
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()

        # Transition grace windows when unlocked: between_slices (45s) & dispatching (180s)
        F.beat(new_term=True, now=now - 10, status="between_slices", pid=os.getpid())
        rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
        self.assertTrue(out[0].startswith("SKIP watch_locked=0 status=between_slices"))

        F.beat(new_term=True, now=now - 60, status="between_slices", pid=os.getpid())
        rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
        self.assertTrue(out[0].startswith("TAKEOVER watch_locked=0 status=between_slices"))

        F.beat(new_term=True, now=now - 100, status="dispatching", pid=os.getpid())
        rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
        self.assertTrue(out[0].startswith("SKIP watch_locked=0 status=dispatching"))

        F.beat(new_term=True, now=now - 200, status="dispatching", pid=os.getpid())
        rc, out = self.run_cmd(W.check_watcher, 2100, now, False)
        self.assertTrue(out[0].startswith("TAKEOVER watch_locked=0 status=dispatching"))

        # Stale token pause takes precedence over everything
        F.pause_session("stale_token (-14)", now=now)
        rc, out = self.run_cmd(W.check_watcher, 2100, now + 1, False)
        self.assertEqual(rc, 1)
        self.assertTrue(out[0].startswith("STALE_TOKEN "))

    def test_detached_poller_watch_and_fetch_end_to_end(self):
        """Real multi-process test: detached poller.py + watch.py + fetch.py."""
        base = tempfile.mkdtemp(prefix="wxpoller-e2e-")
        stub = os.path.join(base, "stub")
        os.makedirs(stub)
        shutil.copy2(os.path.join(CONN_BIN, "wx_crypto.py"), os.path.join(stub, "wx_crypto.py"))
        for fname in ("fetch.py", "poller.py", "watch.py", "inbox.py"):
            shutil.copy2(os.path.join(RELAY_DIR, fname), os.path.join(base, fname))
        with open(os.path.join(base, "local.json"), "w", encoding="utf-8") as fh:
            json.dump(BASE_CFG, fh)

        updates_file = os.path.join(base, "mock_updates.jsonl")
        calls_file = os.path.join(base, "mock_calls.jsonl")
        # File-backed stub wx.py shared across detached poller.py, watch.py, and fetch.py.
        with open(os.path.join(stub, "wx.py"), "w", encoding="utf-8") as fh:
            fh.write(
                "import fcntl, json, os, time\n"
                "DEFAULT_BASE_URL = 'https://ilinkai.weixin.qq.com'\n"
                "DEFAULT_CDN_BASE_URL = 'https://novac2c.cdn.weixin.qq.com/c2c'\n"
                "STALE_TOKEN_ERRCODE = -14\n"
                "MSG_TYPE_USER = 1\nMSG_TYPE_BOT = 2\n"
                "ITEM_TEXT = 1\nITEM_IMAGE = 2\nITEM_VOICE = 3\nITEM_FILE = 4\nITEM_VIDEO = 5\n"
                "TYPING_START = 1\nTYPING_CANCEL = 2\n"
                "BASE = os.environ['WX_RELAY_DIR']\n"
                "UPDATES_F = os.path.join(BASE, 'mock_updates.jsonl')\n"
                "UPDATES_L = os.path.join(BASE, 'mock_updates.lock')\n"
                "CALLS_F = os.path.join(BASE, 'mock_calls.jsonl')\n"
                "def _rec(kind, extra=None):\n"
                "    with open(CALLS_F, 'a', encoding='utf-8') as f:\n"
                "        f.write(json.dumps({'pid': os.getpid(), 'kind': kind, 'extra': extra}) + '\\n')\n"
                "def is_api_ok(r):\n"
                "    return isinstance(r, dict) and r.get('ret', 0) in (0, None) and r.get('errcode', 0) in (0, None)\n"
                "def is_stale_token(r):\n"
                "    return isinstance(r, dict) and (r.get('errcode') == -14 or r.get('ret') == -14)\n"
                "def filter_markdown(t): return t or ''\n"
                "def notify_start(base_url=None):\n"
                "    _rec('notify_start', base_url)\n"
                "    return {'ok': True, 'stale_token': False, 'raw': {'ret': 0}}\n"
                "def get_updates(buf='', timeout_ms=35000, base_url=None):\n"
                "    _rec('get_updates', buf)\n"
                "    time.sleep(0.05)\n"
                "    with open(UPDATES_L, 'a+') as lf:\n"
                "        fcntl.flock(lf, fcntl.LOCK_EX)\n"
                "        try:\n"
                "            if os.path.exists(UPDATES_F):\n"
                "                with open(UPDATES_F, 'r', encoding='utf-8') as f:\n"
                "                    lines = [l for l in f.read().splitlines() if l.strip()]\n"
                "                if lines:\n"
                "                    first = json.loads(lines[0])\n"
                "                    with open(UPDATES_F, 'w', encoding='utf-8') as f:\n"
                "                        f.write('\\n'.join(lines[1:]) + ('\\n' if len(lines) > 1 else ''))\n"
                "                    return first\n"
                "        finally:\n"
                "            fcntl.flock(lf, fcntl.LOCK_UN)\n"
                "    return {'ret': 0, 'msgs': [], 'get_updates_buf': buf}\n"
                "def get_config(uid, context_token=None, base_url=None):\n"
                "    return {'ok': True, 'typing_ticket': 'TKT_E2E'}\n"
                "def send_typing(uid, ticket, status=1, base_url=None):\n"
                "    return {'ok': True}\n"
                "def download_cdn_media(**kw):\n"
                "    return {'ok': False, 'description': 'unused'}\n"
            )

        env = os.environ.copy()
        env["WX_RELAY_DIR"] = base
        env["WX_CONNECTOR_BIN"] = stub
        for var in ("WX_POLLER_MODE", "WX_POLLER_SCRIPT", "WX_OWNER_IDS"):
            env.pop(var, None)

        def push_update(payload):
            lock_p = os.path.join(base, "mock_updates.lock")
            with open(lock_p, "a+") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                try:
                    with open(updates_file, "a", encoding="utf-8") as uf:
                        uf.write(json.dumps(payload, ensure_ascii=False) + "\n")
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)

        try:
            # 1. Queue message 7001 and run watch.py --slice 5 --new-term:
            #    watch.py spawns detached poller.py, wakes via queue.jsonl, and prints RELEVANT 1 (fresh, NOT redelivered).
            push_update({
                "ret": 0,
                "msgs": [wx_msg("7001", [{"type": 1, "text_item": {"text": "第一条消息"}}], ctx_token="CTX_7001")],
                "get_updates_buf": "BUF_7001",
            })
            r1 = subprocess.run(
                [sys.executable, os.path.join(base, "watch.py"), "--slice", "5", "--new-term"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
            lines1 = r1.stdout.splitlines()
            self.assertEqual(lines1[0], "RELEVANT 1")
            rec1 = json.loads(lines1[1])
            self.assertEqual(rec1["message_id"], "7001")
            self.assertNotIn("redelivered", rec1)

            # 2. Verify detached poller.py is STILL running even after watch.py exited!
            st_r = subprocess.run(
                [sys.executable, os.path.join(base, "poller.py"), "status"],
                env=env, capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(st_r.returncode, 0, st_r.stdout + st_r.stderr)
            st1 = json.loads(st_r.stdout)
            self.assertTrue(st1["poller_locked"])
            self.assertTrue(st1["poller_healthy"])
            poller_pid_1 = st1["poller"]["pid"]
            self.assertGreater(poller_pid_1, 1)

            # 3. While NO watch.py is running (agent busy replying), send message 7002:
            #    poller.py must keep WeChat online and persist 7002 into queue.jsonl + state.json!
            push_update({
                "ret": 0,
                "msgs": [wx_msg("7002", [{"type": 1, "text_item": {"text": "回复期间发来的第二条"}}], ctx_token="CTX_7002")],
                "get_updates_buf": "BUF_7002",
            })
            deadline = time.time() + 3.0
            while time.time() < deadline:
                state_p = os.path.join(base, "state.json")
                if os.path.exists(state_p):
                    with open(state_p, encoding="utf-8") as sf:
                        if json.load(sf).get("get_updates_buf") == "BUF_7002":
                            break
                time.sleep(0.05)
            with open(os.path.join(base, "state.json"), encoding="utf-8") as sf:
                self.assertEqual(json.load(sf).get("get_updates_buf"), "BUF_7002")

            # 4. Run fetch.py while poller.py is healthy:
            #    fetch.py must read 7002 from local queue and NEVER race get_updates!
            r_fetch = subprocess.run(
                [sys.executable, os.path.join(base, "fetch.py")],
                env=env, capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(r_fetch.returncode, 0, r_fetch.stdout + r_fetch.stderr)
            flines = r_fetch.stdout.splitlines()
            self.assertEqual(flines[0], "RELEVANT 1")
            rec2 = json.loads(flines[1])
            self.assertEqual(rec2["message_id"], "7002")
            self.assertNotIn("redelivered", rec2)
            with open(calls_file, encoding="utf-8") as cf:
                gu_pids = {
                    json.loads(line)["pid"]
                    for line in cf
                    if line.strip() and json.loads(line)["kind"] == "get_updates"
                }
            # Only the single background poller PID ever called get_updates!
            self.assertEqual(gu_pids, {poller_pid_1})

            # 5. Smooth handover (--new-term): replaces old poller with fresh PID & new term_id.
            r_ho = subprocess.run(
                [sys.executable, os.path.join(base, "watch.py"), "--slice", "1", "--new-term"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(r_ho.returncode, 0, r_ho.stdout + r_ho.stderr)
            self.assertEqual(r_ho.stdout.splitlines(), ["NONE"])
            st_r2 = subprocess.run(
                [sys.executable, os.path.join(base, "poller.py"), "status"],
                env=env, capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(st_r2.returncode, 0, st_r2.stdout + st_r2.stderr)
            st2 = json.loads(st_r2.stdout)
            self.assertTrue(st2["poller_healthy"])
            self.assertNotEqual(st2["poller"]["pid"], poller_pid_1)
            self.assertEqual(st2["poller"]["term_id"], st2["watcher"]["term_id"])
        finally:
            subprocess.run(
                [sys.executable, os.path.join(base, "poller.py"), "stop"],
                env=env, capture_output=True, text=True, timeout=5,
            )
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=1)
