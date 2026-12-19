#!/usr/bin/env python3
"""Long-poll watch slice and deterministic supervisor check for Muse WeChat ClawBot.

Architecture (decoupled background poller + watcher slices):
- A detached background daemon (`poller.py`, holding `poller.lock`) maintains the
  continuous ~35s `getupdates` long-poll loop so WeChat stays online even while
  the Muse agent is reading memory/media, generating replies, or switching slices.
- `watch.py` (holding `watch.lock`) keeps `poller.py` alive, refreshes
  `watcher-state.json`, wakes within ~0.5s whenever `poller.py` persists an
  inbound message to `queue.jsonl`, and falls back to inline `getupdates` (with
  in-place retry backoff) if `poller.py` is absent or cannot run.
- `watch.py --check` performs a deterministic real `flock(watch.lock)` probe
  (0-second false-alive blind spot) and tells the 5-minute Muse cron whether to
  `SKIP`, `TAKEOVER`, `HANDOVER`, or halt on `STALE_TOKEN`.

Output protocol (slice mode):
- "RELEVANT <n>" + JSON digest lines (fresh or redelivered pending messages)
- "NONE" when the slice elapsed quietly
- "LOCKED" when another watcher holds watch.lock
- "STALE_TOKEN ..." (exit 1) when WeChat returns errcode=-14
- "ERROR ..." (exit 1) on repeated inline API/network failures (cursor unchanged)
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

LOCK = F.WATCH_LOCK
INLINE_RETRY_BACKOFF = (2.0, 5.0, 15.0)


def _arg_int(argv: list, flag: str, default: int) -> int:
    if flag in argv:
        idx = argv.index(flag)
        if idx + 1 < len(argv):
            return int(argv[idx + 1])
    return default


def _emit_due(due: list, pid: int, term_id: str = "") -> int:
    claims = F.load_claims()
    fresh, redelivered = F.classify_due(due, claims=claims)
    keys = [F.record_key(r) for r in due]
    F.claim(keys)
    F.record_dispatch(keys, term_id=term_id or None)
    F.beat(status="dispatching", pid=pid)
    print("RELEVANT %d" % len(due))
    for line in F.format_batch(fresh, term_id=term_id or None):
        print(line)
    for line in F.format_batch(redelivered, redelivered=True):
        print(line)
    return 0


def check_watcher(takeover_age: int = None, now: float = None,
                  ensure_poller_alive: bool = True) -> int:
    """Deterministic supervisor check using real flock(watch.lock) probing."""
    now = time.time() if now is None else now
    takeover_age = F.HANDOVER_SECS if takeover_age is None else int(takeover_age)

    os.makedirs(BASE, exist_ok=True)
    rem = F.session_pause_remaining(now=now)
    if rem > 0:
        print("STALE_TOKEN paused for %ds (errcode -14; re-scan QR login)" % rem)
        return 1

    watch_locked = F.is_lock_held(LOCK)
    ws = F.load_watcher_state()
    started = ws.get("started_at")
    beat_at = ws.get("beat_at")
    status = str(ws.get("status") or "")
    has_started = isinstance(started, (int, float)) and not isinstance(started, bool)
    has_beat = isinstance(beat_at, (int, float)) and not isinstance(beat_at, bool)
    age = int(max(0, now - started)) if has_started else -1
    beat_age = int(max(0, now - beat_at)) if has_beat else -1

    # Self-heal the background poller even on SKIP turns so WeChat never stays offline.
    poller_note = "inline"
    if ensure_poller_alive and os.path.isfile(F.poller_script_path()):
        healthy, preason, _ = F.poller_is_healthy(now=now)
        if preason == "stale_token":
            print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
            return 1
        if healthy:
            poller_note = "alive"
        else:
            ens = F.ensure_poller(handover=False, term_id=ws.get("term_id"))
            if ens.get("stale_token"):
                print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
                return 1
            poller_note = ens.get("action") if ens.get("ok") else "inline_fallback"

    if watch_locked:
        if age >= takeover_age:
            print("HANDOVER watch_locked=1 age=%ds takeover_age=%ds poller=%s" % (
                age, takeover_age, poller_note))
            return 0
        print("SKIP watch_locked=1 age=%ds beat_age=%ds poller=%s" % (
            age, beat_age, poller_note))
        return 0

    # No process currently holds watch.lock. Allow only brief, explicit transition windows.
    if has_started and age >= takeover_age:
        print("HANDOVER watch_locked=0 status=%s age=%ds takeover_age=%ds poller=%s" % (
            status or "unknown", age, takeover_age, poller_note))
        return 0

    if status == "dispatching" and has_beat and beat_age < F.DISPATCH_GRACE_SECS:
        print("SKIP watch_locked=0 status=dispatching age=%ds beat_age=%ds poller=%s" % (
            age, beat_age, poller_note))
        return 0

    if status == "between_slices" and has_beat and beat_age < F.BETWEEN_SLICES_GRACE_SECS:
        print("SKIP watch_locked=0 status=between_slices age=%ds beat_age=%ds poller=%s" % (
            age, beat_age, poller_note))
        return 0

    print("TAKEOVER watch_locked=0 status=%s age=%ds beat_age=%ds poller=%s" % (
        status or "none", age, beat_age, poller_note))
    return 0


def _run_queue_watch(deadline: float, term_id: str, pid: int) -> int:
    """Wait on queue.jsonl while detached poller.py performs continuous getupdates.

    Returns 0/1 when slice completes, or -1 to request seamless fallback to inline mode.
    """
    last_beat = time.time()
    last_health = time.time()
    poller_restarts = 0

    while True:
        now = time.time()
        if now - last_beat >= 15.0:
            F.beat(status="watching", pid=pid)
            last_beat = now

        rem = F.session_pause_remaining(now=now)
        if rem > 0:
            F.beat(status="exited", pid=pid)
            print("STALE_TOKEN paused for %ds (errcode -14; re-scan QR login)" % rem)
            return 1

        pst = F.load_poller_state()
        if pst.get("stale_token"):
            F.beat(status="exited", pid=pid)
            print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
            return 1

        due = F.due_pending(now=now)
        if due:
            return _emit_due(due, pid=pid, term_id=term_id)

        remaining = deadline - now
        if remaining <= 0:
            F.beat(status="between_slices", pid=pid)
            print("NONE")
            return 0

        if now - last_health >= 5.0:
            last_health = now
            healthy, reason, _ = F.poller_is_healthy(now=now)
            if reason == "stale_token":
                F.beat(status="exited", pid=pid)
                print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
                return 1
            if not healthy:
                if poller_restarts >= 2:
                    return -1
                poller_restarts += 1
                ens = F.ensure_poller(handover=False, term_id=term_id)
                if ens.get("stale_token"):
                    F.beat(status="exited", pid=pid)
                    print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
                    return 1
                if not ens.get("ok"):
                    return -1

        time.sleep(min(0.2, max(0.05, remaining)))


def _run_inline_watch(deadline: float, new_term: bool, pid: int,
                      max_errors: int = 3, backoff_schedule=None) -> int:
    """Inline getupdates loop with in-place retry backoff (single-poller safe)."""
    schedule = INLINE_RETRY_BACKOFF if backoff_schedule is None else backoff_schedule

    # Ensure no detached poller races getupdates against this inline loop.
    if F.is_lock_held(F.POLLER_LOCK):
        F.stop_poller(timeout_secs=2.0)

    poller_fh = open(F.POLLER_LOCK, "a+")
    try:
        try:
            fcntl.flock(poller_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Another poller grabbed poller.lock; avoid dual-polling by falling back to queue-watch.
            poller_fh.close()
            poller_fh = None
            return _run_queue_watch(deadline, term_id="", pid=pid)

        ns = F.maybe_notify_start(force=new_term)
        if ns.get("stale_token"):
            F.beat(status="exited", pid=pid)
            print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
            return 1

        consec_errors = 0
        while True:
            F.beat(status="watching", pid=pid)
            due = F.due_pending()
            if due:
                return _emit_due(due, pid=pid)

            remaining = deadline - time.time()
            if remaining <= 0:
                F.beat(status="between_slices", pid=pid)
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
                consec_errors += 1
                err_msg = str(exc)[:200]
                if consec_errors >= max_errors:
                    F.beat(status="exited", pid=pid)
                    print("ERROR " + err_msg)
                    return 1
                idx = min(consec_errors - 1, len(schedule) - 1)
                wait_s = min(schedule[idx], max(0.0, deadline - time.time()))
                if wait_s > 0:
                    time.sleep(wait_s)
                continue

            if F.wx.is_stale_token(resp):
                F.pause_session("stale_token (-14)")
                F.beat(status="exited", pid=pid)
                print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
                return 1
            if not F.wx.is_api_ok(resp):
                consec_errors += 1
                err_msg = str(resp.get("errmsg") or resp)[:200]
                if consec_errors >= max_errors:
                    F.beat(status="exited", pid=pid)
                    print("ERROR " + err_msg)
                    return 1
                idx = min(consec_errors - 1, len(schedule) - 1)
                wait_s = min(schedule[idx], max(0.0, deadline - time.time()))
                if wait_s > 0:
                    time.sleep(wait_s)
                continue

            consec_errors = 0
            relevant = F.ingest_response(
                resp, st["get_updates_buf"], st["longpolling_timeout_ms"]
            )
            if relevant:
                rel_keys = [F.record_key(r) for r in relevant]
                F.claim(rel_keys)
                F.record_dispatch(rel_keys)
                F.beat(status="dispatching", pid=pid)
                print("RELEVANT %d" % len(relevant))
                for line in F.format_batch(relevant):
                    print(line)
                return 0
    finally:
        if poller_fh is not None:
            try:
                fcntl.flock(poller_fh, fcntl.LOCK_UN)
            except Exception:
                pass
            poller_fh.close()


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)

    if "--check" in args:
        takeover_age = _arg_int(args, "--takeover-age", F.HANDOVER_SECS)
        return check_watcher(takeover_age=takeover_age)

    slice_secs = _arg_int(args, "--slice", 600)
    wait_lock = _arg_int(args, "--wait-lock", 0)
    max_errors = _arg_int(args, "--max-errors", 3)
    new_term = "--new-term" in args
    force_inline = "--inline" in args

    os.makedirs(BASE, exist_ok=True)
    lock_fh = open(LOCK, "a+")
    wait_deadline = time.time() + wait_lock
    while True:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                lock_fh.seek(0)
                lock_fh.truncate()
                lock_fh.write("%d\n" % os.getpid())
                lock_fh.flush()
            except Exception:
                pass
            break
        except OSError:
            if time.time() >= wait_deadline:
                print("LOCKED")
                lock_fh.close()
                return 0
            time.sleep(min(0.5, max(0.05, wait_deadline - time.time())))

    pid = os.getpid()
    try:
        ws = F.beat(new_term=new_term, status="watching", pid=pid)
        term_id = ws.get("term_id") or ""
        rem = F.session_pause_remaining()
        if rem > 0:
            F.beat(status="exited", pid=pid)
            print("STALE_TOKEN paused for %ds (errcode -14; re-scan QR login)" % rem)
            return 1

        deadline = time.time() + slice_secs
        use_poller = (
            not force_inline
            and os.environ.get("WX_POLLER_MODE", "").strip().lower() != "inline"
            and os.path.isfile(F.poller_script_path())
        )
        if use_poller:
            ens = F.ensure_poller(handover=new_term, term_id=term_id)
            if ens.get("stale_token"):
                F.beat(status="exited", pid=pid)
                print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
                return 1
            if ens.get("ok"):
                rc = _run_queue_watch(deadline, term_id=term_id, pid=pid)
                if rc != -1:
                    return rc
            # Seamless fallback to inline polling if poller.py failed to start/stay alive.

        return _run_inline_watch(
            deadline,
            new_term=new_term,
            pid=pid,
            max_errors=max_errors,
        )
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())
