#!/usr/bin/env python3
"""Keep WeChat ClawBot 'typing...' alive while the agent handles a message.

Fetches/reuses typing_ticket via getconfig, sends sendtyping(status=1)
every 5s until the message key appears in handled.txt (or timeout), then
sends sendtyping(status=2) to cleanly clear the typing indicator.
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

LOG = os.path.join(BASE, "typing_keeper.log")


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
    pidfile = "/tmp/wx-typing-%s.pid" % digest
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


def main() -> int:
    argv = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry_run = len(argv) != len(sys.argv) - 1
    if len(argv) < 2:
        print("usage: typing_keeper.py <user_id> <user_id:message_id> "
              "[--interval 5] [--max-secs 600] [--dry-run]", file=sys.stderr)
        return 2
    user_id = argv[0]
    key = argv[1]
    interval = 5.0
    max_secs = 600.0
    i = 2
    while i < len(argv):
        if argv[i] == "--interval" and i + 1 < len(argv):
            interval = float(argv[i + 1])
            i += 2
        elif argv[i] == "--max-secs" and i + 1 < len(argv):
            max_secs = float(argv[i + 1])
            i += 2
        else:
            i += 1

    if already_running(key):
        log("skip %s keeper already running" % key)
        return 0

    ticket = "" if dry_run else F.get_or_fetch_typing_ticket(user_id)
    if not dry_run and not ticket:
        log("stop %s no typing_ticket available" % key)
        return 0

    log("start %s user=%s" % (key, user_id))
    deadline = time.time() + max_secs
    try:
        while time.time() < deadline:
            if is_handled(key):
                log("stop %s handled" % key)
                return 0
            if dry_run:
                print("DRY typing user=%s key=%s" % (user_id, key), flush=True)
            else:
                try:
                    F.wx.send_typing(
                        user_id, ticket, status=F.wx.TYPING_START,
                        base_url=F.BASE_URL,
                    )
                except Exception:
                    pass
            end = time.time() + interval
            while time.time() < end:
                if is_handled(key):
                    log("stop %s handled" % key)
                    return 0
                time.sleep(0.5)
        log("stop %s timeout %.0fs" % (key, max_secs))
        return 0
    finally:
        if not dry_run and ticket:
            try:
                F.wx.send_typing(
                    user_id, ticket, status=F.wx.TYPING_CANCEL,
                    base_url=F.BASE_URL,
                )
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
