#!/usr/bin/env python3
"""Watch one WeChat message and post a single hint if handling stalls.

Polls handled.txt; if the message is still open after --threshold seconds
(default 300s), posts ONE polite hint via WeChat sendmessage using the
stored context_token (useful when the Muse agent is paused on an approval
card). Pure script: zero tokens, exits as soon as handled.
"""
import hashlib
import os
import sys
import time

BASE = os.environ.get(
    "WX_RELAY_DIR", os.path.expanduser("~/workspace/weixin-relay"))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import fetch as F  # noqa: E402

LOG = os.path.join(BASE, "stuck_watchdog.log")
HINT = ("这条处理得有点久了，我还在处理。"
        "如果 Muse 里有确认卡在等你，去点一下就会继续。")


def log(msg: str) -> None:
    try:
        os.makedirs(BASE, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S %Z") + " " + msg + "\n")
    except Exception:
        pass


def is_handled(key: str) -> bool:
    return key in F.load_handled()


def already_running(key: str) -> bool:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    pidfile = "/tmp/wx-stuck-%s.pid" % digest
    try:
        with open(pidfile, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        pass
    try:
        with open(pidfile, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except Exception:
        pass
    return False


def wait_slice(key: str, secs: float) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if is_handled(key):
            return True
        time.sleep(min(1.0, max(0.05, end - time.time())))
    return is_handled(key)


def main() -> int:
    argv = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry_run = len(argv) != len(sys.argv) - 1
    if len(argv) < 2:
        print("usage: stuck_watchdog.py <user_id> <user_id:message_id> "
              "[--threshold 300] [--interval 15] [--max-secs 7200] [--dry-run]",
              file=sys.stderr)
        return 2
    user_id = argv[0]
    key = argv[1]
    threshold = 300.0
    interval = 15.0
    max_secs = 7200.0
    i = 2
    while i < len(argv):
        if argv[i] == "--threshold" and i + 1 < len(argv):
            threshold = float(argv[i + 1])
            i += 2
        elif argv[i] == "--interval" and i + 1 < len(argv):
            interval = float(argv[i + 1])
            i += 2
        elif argv[i] == "--max-secs" and i + 1 < len(argv):
            max_secs = float(argv[i + 1])
            i += 2
        else:
            i += 1

    if already_running(key):
        log("skip %s watchdog already running" % key)
        return 0
    log("start %s user=%s threshold=%.0fs" % (key, user_id, threshold))
    started = time.time()
    deadline = started + max_secs
    hinted = False
    while time.time() < deadline:
        if not hinted:
            remain = started + threshold - time.time()
            if remain > 0:
                if wait_slice(key, min(remain, interval)):
                    log("stop %s handled" % key)
                    return 0
                continue
            if dry_run:
                print("DRY hint user=%s key=%s" % (user_id, key), flush=True)
                log("hint %s (dry-run)" % key)
            else:
                try:
                    rec = F.find_record(key) or {}
                    tok = rec.get("context_token") or F.get_context_token(user_id)
                    if tok:
                        F.wx.send_text(user_id, HINT, context_token=tok,
                                       base_url=F.BASE_URL)
                        log("hint %s sent" % key)
                    else:
                        log("hint %s skipped (no context_token)" % key)
                except Exception as exc:
                    log("hint %s FAILED %s" % (key, str(exc)[:120]))
            hinted = True
        if wait_slice(key, interval):
            log("stop %s handled (after hint)" % key)
            return 0
    log("stop %s timeout %.0fs hinted=%s" % (key, max_secs, hinted))
    return 0


if __name__ == "__main__":
    sys.exit(main())
