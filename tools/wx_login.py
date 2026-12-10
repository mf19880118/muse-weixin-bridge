#!/usr/bin/env python3
"""Standalone WeChat ClawBot (iLink) QR-code login helper.

Run this on your own computer (zero third-party dependencies, Python 3 stdlib
only) to obtain a fresh ClawBot bot_token, ilink_bot_id, ilink_user_id and
baseurl via WeChat QR scan.

After login succeeds, paste `bot_token` ONLY into Muse's secure credential
form (never paste it into a chat message), and put `ilink_user_id` into
`owner_ids` in ~/workspace/weixin-relay/local.json.
"""
import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

FIXED_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_BOT_TYPE = "3"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)  # 132106
MAX_QR_REFRESH = 3
POLL_TIMEOUT_SECS = 35.0


def _random_uin() -> str:
    val = struct.unpack(">I", os.urandom(4))[0]
    return base64.b64encode(str(val).encode("utf-8")).decode("ascii")


def _common_headers() -> dict:
    return {
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
    }


def fetch_qrcode(base_url: str = FIXED_BASE_URL,
                 bot_type: str = DEFAULT_BOT_TYPE) -> dict:
    url = "%s/ilink/bot/get_bot_qrcode?bot_type=%s" % (
        base_url.rstrip("/"), urllib.parse.quote(bot_type, safe=""))
    body = json.dumps({"local_token_list": []}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _random_uin(),
        **_common_headers(),
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def poll_qr_status(base_url: str, qrcode: str,
                   verify_code: str = None) -> dict:
    endpoint = "ilink/bot/get_qrcode_status?qrcode=%s" % urllib.parse.quote(qrcode, safe="")
    if verify_code:
        endpoint += "&verify_code=%s" % urllib.parse.quote(verify_code, safe="")
    url = base_url.rstrip("/") + "/" + endpoint
    req = urllib.request.Request(url, headers=_common_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=POLL_TIMEOUT_SECS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (socket.timeout, TimeoutError):
        return {"status": "wait"}
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
            return {"status": "wait"}
        return {"status": "wait", "network_error": str(exc)}
    except Exception as exc:
        return {"status": "wait", "network_error": str(exc)}


def show_qr(qrcode_url: str) -> None:
    """Render an ASCII/UTF-8 QR code if a local renderer is available, plus URL."""
    printed_qr = False
    try:
        import qrcode as qr_lib  # type: ignore
        qr = qr_lib.QRCode(border=2)
        qr.add_data(qrcode_url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
        printed_qr = True
    except Exception:
        pass
    if not printed_qr:
        qrenc = shutil.which("qrencode")
        if qrenc:
            try:
                proc = subprocess.run(
                    [qrenc, "-t", "ANSIUTF8", qrcode_url],
                    check=False,
                )
                printed_qr = proc.returncode == 0
            except Exception:
                pass
    if not printed_qr:
        npx = shutil.which("npx")
        if npx:
            try:
                proc = subprocess.run(
                    [npx, "--yes", "qrcode-terminal", qrcode_url],
                    check=False,
                    timeout=20,
                )
                printed_qr = proc.returncode == 0
            except Exception:
                pass
    if not printed_qr:
        print("（终端未渲染图形二维码，直接用浏览器打开下方链接即可看到二维码并用微信扫码）")
    print("\n若终端二维码无法扫描，也可以直接用浏览器打开以下链接：\n%s\n" % qrcode_url)


def run_login(bot_type: str = DEFAULT_BOT_TYPE, timeout_secs: int = 480,
              save_file: str = None, input_fn=input) -> dict:
    qr_resp = fetch_qrcode(FIXED_BASE_URL, bot_type)
    qrcode = qr_resp.get("qrcode", "")
    qrcode_url = qr_resp.get("qrcode_img_content", "")
    if not qrcode or not qrcode_url:
        return {"ok": False, "message": "获取二维码失败: %s" % qr_resp}

    print("请用手机微信扫描下方二维码连接 ClawBot：")
    show_qr(qrcode_url)

    current_base = FIXED_BASE_URL
    pending_code = None
    scanned_shown = False
    refresh_count = 1
    deadline = time.time() + max(timeout_secs, 30)

    while time.time() < deadline:
        st = poll_qr_status(current_base, qrcode, verify_code=pending_code)
        status = st.get("status", "wait")

        if status == "wait":
            time.sleep(1.0)
            continue

        if status == "scaned":
            if pending_code:
                pending_code = None
            if not scanned_shown:
                print("已扫码，请在手机微信上确认连接...")
                scanned_shown = True
            time.sleep(1.0)
            continue

        if status == "scaned_but_redirect":
            host = (st.get("redirect_host") or "").strip()
            if host:
                current_base = "https://" + host
                print("已切换到区域接入点：%s" % host)
            time.sleep(0.5)
            continue

        if status == "need_verifycode":
            prompt = (
                "验证码不匹配，请重新输入手机微信显示的数字："
                if pending_code else
                "请输入手机微信上显示的配对数字："
            )
            pending_code = input_fn(prompt).strip()
            continue

        if status in ("expired", "verify_code_blocked"):
            pending_code = None
            refresh_count += 1
            if refresh_count > MAX_QR_REFRESH:
                return {"ok": False, "message": "二维码多次失效或校验受阻，请重新运行脚本。"}
            print("二维码已刷新 (%d/%d)，请重新扫码：" % (refresh_count, MAX_QR_REFRESH))
            qr_resp = fetch_qrcode(FIXED_BASE_URL, bot_type)
            qrcode = qr_resp.get("qrcode", "")
            qrcode_url = qr_resp.get("qrcode_img_content", "")
            current_base = FIXED_BASE_URL
            scanned_shown = False
            show_qr(qrcode_url)
            continue

        if status == "binded_redirect":
            return {"ok": True, "already_connected": True,
                    "message": "该 ClawBot 已绑定过当前凭据。"}

        if status == "confirmed":
            result = {
                "ok": True,
                "ilink_bot_id": st.get("ilink_bot_id", ""),
                "ilink_user_id": st.get("ilink_user_id", ""),
                "base_url": st.get("baseurl") or FIXED_BASE_URL,
                "bot_token": st.get("bot_token", ""),
            }
            if save_file:
                out_path = os.path.abspath(os.path.expanduser(save_file))
                parent = os.path.dirname(out_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out_path, "w", encoding="utf-8") as fh:
                    json.dump(result, fh, ensure_ascii=False, indent=2)
                try:
                    os.chmod(out_path, 0o600)
                except OSError:
                    pass
            return result

        time.sleep(1.0)

    return {"ok": False, "message": "登录超时，请重试。"}


def main() -> int:
    parser = argparse.ArgumentParser(description="WeChat ClawBot QR login helper")
    parser.add_argument("--bot-type", default=DEFAULT_BOT_TYPE)
    parser.add_argument("--timeout", type=int, default=480)
    parser.add_argument("--save-file", default=None,
                        help="optional local file (0600) outside the repo to save credentials")
    parser.add_argument("--json", action="store_true",
                        help="print raw JSON result on stdout")
    args = parser.parse_args()

    res = run_login(bot_type=args.bot_type, timeout_secs=args.timeout,
                    save_file=args.save_file)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if not res.get("ok"):
        print("登录失败：%s" % res.get("message", res), file=sys.stderr)
        return 1
    if res.get("already_connected"):
        print(res["message"])
        return 0

    print("\n✅ 微信 ClawBot 扫码连接成功！\n")
    print("ilink_bot_id  : %s" % res["ilink_bot_id"])
    print("ilink_user_id : %s  （填入 local.json 的 owner_ids）" % res["ilink_user_id"])
    print("base_url      : %s" % res["base_url"])
    if args.save_file:
        print("凭据已保存到  : %s（权限 0600，请勿提交到任何仓库）" % os.path.abspath(os.path.expanduser(args.save_file)))
    else:
        print("bot_token     : %s" % res["bot_token"])
    print("\n安全提醒：请把 bot_token 仅填入 Muse 生成的安全凭据页面，不要发在聊天里。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
