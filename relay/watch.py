#!/usr/bin/env python3
"""Long-poll watch slice for Muse WeChat ClawBot.

Runs in the same supervisor-plus-watcher pattern as muse-telegram-hub:
a 10-minute Muse cron checks watcher-state.json and either exits at once
(watcher healthy) or runs a ~60-minute watcher term looping watch slices
(default 600s).

Each slice holds watch.lock, keeps watcher-state.json fresh on every poll,
long-polls WeChat iLink getupdates (~35s server-side waits, respecting
server longpolling_timeout_ms), and prints:
- "RELEVANT <n>" + JSON digest lines (redelivered pending or fresh msgs)
- "NONE" when the slice elapsed quietly
- "LOCKED" when another watcher holds watch.lock
- "STALE_TOKEN ..." (exit 1) when WeChat returns errcode=-14
- "ERROR ..." (exit 1) on API/network failures (cursor not advanced)
"""
import fcntl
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

LOCK = os.path.join(BASE, "watch.lock")


def main() -> int:
    slice_secs = 600
    if "--slice" in sys.argv:
        slice_secs = int(sys.argv[sys.argv.index("--slice") + 1])
    wait_lock = 0
    if "--wait-lock" in sys.argv:
        wait_lock = int(sys.argv[sys.argv.index("--wait-lock") + 1])
    new_term = "--new-term" in sys.argv

    os.makedirs(BASE, exist_ok=True)
    lock_fh = open(LOCK, "w")
    wait_deadline = time.time() + wait_lock
    while True:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() >= wait_deadline:
                print("LOCKED")
                lock_fh.close()
                return 0
            time.sleep(min(5.0, max(0.1, wait_deadline - time.time())))

    try:
        F.beat(new_term=new_term)
        rem = F.session_pause_remaining()
        if rem > 0:
            print("STALE_TOKEN paused for %ds (errcode -14; re-scan QR login)" % rem)
            return 1
        ns = F.maybe_notify_start(force=new_term)
        if ns.get("stale_token"):
            print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
            return 1

        deadline = time.time() + slice_secs
        while True:
            F.beat()
            due = F.due_pending()
            if due:
                F.claim([F.record_key(r) for r in due])
                print("RELEVANT %d" % len(due))
                for line in F.format_batch(due, redelivered=True):
                    print(line)
                return 0

            remaining = deadline - time.time()
            if remaining <= 0:
                print("NONE")
                return 0

            st = F.load_state()
            poll_ms = min(int(st["longpolling_timeout_ms"] or 35000),
                          max(2000, int(remaining * 1000)))
            try:
                resp = F.wx.get_updates(
                    st["get_updates_buf"],
                    timeout_ms=poll_ms,
                    base_url=F.BASE_URL,
                )
            except Exception as exc:
                print("ERROR " + str(exc)[:200])
                return 1

            if F.wx.is_stale_token(resp):
                F.pause_session("stale_token (-14)")
                print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
                return 1
            if not F.wx.is_api_ok(resp):
                print("ERROR " + str(resp.get("errmsg") or resp)[:200])
                return 1

            relevant = F.ingest_response(
                resp, st["get_updates_buf"], st["longpolling_timeout_ms"]
            )
            if relevant:
                F.claim([F.record_key(r) for r in relevant])
                F.beat()
                print("RELEVANT %d" % len(relevant))
                for line in F.format_batch(relevant):
                    print(line)
                return 0
    finally:
        lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())
