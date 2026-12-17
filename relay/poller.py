#!/usr/bin/env python3
"""Detached background iLink Bot getupdates long-poll daemon.

Keeps WeChat ClawBot continuously online by decoupling the 35s `getupdates`
long-poll loop from the Muse agent turn lifecycle:

- Holds an exclusive `fcntl.flock` on `poller.lock` (single poller per bot_token).
- Immediately persists inbound messages to `queue.jsonl` and advances `state.json`
  without waiting for the LLM to read identity/memory, analyze media, or reply.
- Retries transient network/API errors in-place with bounded backoff instead of
  exiting and dropping WeChat offline.
- Pauses immediately on `errcode == -14` (`STALE_TOKEN`) to avoid hammering WeChat.
- Handles `SIGTERM` gracefully: never interrupts mid-ingest/cursor-commit, yet
  exits within <100ms from an idle long-poll during smooth term handover.

Subcommands:
    poller.py run     [--wait-lock 10] [--max-secs 7200] [--term-id ID] [--notify-start]
    poller.py ensure  [--handover] [--term-id ID]
    poller.py status
    poller.py stop
"""
import argparse
import fcntl
import json
import os
import signal
import sys
import time

RELAY_DIR = os.path.dirname(os.path.abspath(__file__))
if RELAY_DIR not in sys.path:
    sys.path.insert(0, RELAY_DIR)
import fetch as F  # noqa: E402

RETRY_BACKOFF = (2.0, 2.0, 5.0, 15.0, 15.0, 15.0, 15.0, 15.0, 30.0, 30.0)
LOG_MAX_BYTES = 512 * 1024
LOG_KEEP_BYTES = 256 * 1024

_STOP = False
_IN_CRITICAL = False


class _PollerStop(BaseException):
    """Signal-driven clean exit outside the ingest/cursor critical section."""


def _handle_stop_signal(signum, frame):
    global _STOP
    _STOP = True
    if not _IN_CRITICAL:
        raise _PollerStop()


def _log(msg: str) -> None:
    try:
        os.makedirs(F.BASE, exist_ok=True)
        if os.path.exists(F.POLLER_LOG) and os.path.getsize(F.POLLER_LOG) > LOG_MAX_BYTES:
            with open(F.POLLER_LOG, "rb") as fh:
                fh.seek(-LOG_KEEP_BYTES, os.SEEK_END)
                tail = fh.read()
            nl = tail.find(b"\n")
            if nl >= 0:
                tail = tail[nl + 1:]
            tmp = F.POLLER_LOG + ".tmp." + str(os.getpid())
            with open(tmp, "wb") as out:
                out.write(tail)
            os.replace(tmp, F.POLLER_LOG)
        line = "%s [pid=%d] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), msg)
        with open(F.POLLER_LOG, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def _sleep_interruptible(secs: float) -> None:
    deadline = time.time() + max(0.0, secs)
    while time.time() < deadline:
        if _STOP:
            raise _PollerStop()
        time.sleep(min(0.2, max(0.01, deadline - time.time())))


def acquire_poller_lock(wait_secs: float):
    os.makedirs(F.BASE, exist_ok=True)
    fh = open(F.POLLER_LOCK, "a+")
    deadline = time.time() + max(0.0, wait_secs)
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fh.seek(0)
                fh.truncate()
                fh.write("%d\n" % os.getpid())
                fh.flush()
            except Exception:
                pass
            return fh
        except OSError:
            if _STOP or time.time() >= deadline:
                fh.close()
                return None
            time.sleep(min(0.05, max(0.01, deadline - time.time())))


def run_poller(wait_lock: float = 10.0, max_secs: int = 7200,
               max_errors: int = 10, term_id: str = "",
               notify_start: bool = False, max_polls: int = 0,
               backoff_schedule=None) -> int:
    global _STOP, _IN_CRITICAL
    _STOP = False
    _IN_CRITICAL = False
    schedule = RETRY_BACKOFF if backoff_schedule is None else backoff_schedule

    os.makedirs(F.BASE, exist_ok=True)
    rem = F.session_pause_remaining()
    if rem > 0:
        st = F.load_poller_state()
        st.update({
            "pid": os.getpid(),
            "beat_at": int(time.time()),
            "stale_token": True,
            "last_error": "paused for %ds (errcode -14)" % rem,
        })
        F.save_poller_state(st)
        _log("exiting: stale_token paused for %ds" % rem)
        return 1

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)
    try:
        signal.signal(signal.SIGTERM, _handle_stop_signal)
        signal.signal(signal.SIGINT, _handle_stop_signal)
    except ValueError:
        # Running off the main thread in tests; skip signal registration.
        prev_sigterm = prev_sigint = None

    lock_fh = acquire_poller_lock(wait_lock)
    if lock_fh is None:
        _log("skip: another poller already holds poller.lock")
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
        return 0

    now = time.time()
    prev_st = F.load_poller_state()
    state = {
        "pid": os.getpid(),
        "term_id": term_id or "",
        "started_at": int(now),
        "beat_at": int(now),
        "poll_ok_at": 0,
        "polls": 0,
        "ingested": 0,
        "consecutive_errors": 0,
        "consecutive_timeouts": 0,
        "last_error": "",
        "last_err_at": 0,
        "notified_at": int(prev_st.get("notified_at") or 0),
        "stale_token": False,
    }
    F.save_poller_state(state)
    _log("started term_id=%s max_secs=%d" % (term_id or "-", max_secs))

    deadline = (now + max_secs) if max_secs > 0 else 0.0
    rc = 0
    try:
        ns = F.maybe_notify_start(force=notify_start, update_watcher=False)
        if ns.get("stale_token"):
            state["stale_token"] = True
            state["last_error"] = "stale_token (-14) on notifyStart"
            state["beat_at"] = int(time.time())
            F.save_poller_state(state)
            _log("stale_token (-14) on startup notifyStart")
            return 1
        if ns.get("notified_at"):
            state["notified_at"] = int(ns["notified_at"])
            F.save_poller_state(state)

        while True:
            if _STOP:
                break
            if deadline and time.time() >= deadline:
                _log("reached max_secs=%d, exiting cleanly" % max_secs)
                break
            if max_polls > 0 and state["polls"] >= max_polls:
                break

            rem = F.session_pause_remaining()
            if rem > 0:
                state["stale_token"] = True
                state["last_error"] = "paused for %ds (errcode -14)" % rem
                state["beat_at"] = int(time.time())
                F.save_poller_state(state)
                _log("stale_token guard active (%ds remaining)" % rem)
                rc = 1
                break

            cur = F.load_state()
            poll_ms = int(cur.get("longpolling_timeout_ms") or 35000)
            poll_ms = max(5000, min(60000, poll_ms))

            try:
                resp = F.wx.get_updates(
                    cur["get_updates_buf"],
                    timeout_ms=poll_ms,
                    base_url=F.BASE_URL,
                )
            except _PollerStop:
                raise
            except Exception as exc:
                err_msg = ("%s: %s" % (type(exc).__name__, str(exc)))[:200]
                state["consecutive_errors"] += 1
                state["last_error"] = err_msg
                state["last_err_at"] = int(time.time())
                state["beat_at"] = int(time.time())
                F.save_poller_state(state)
                _log("get_updates exception (%d/%d): %s" % (
                    state["consecutive_errors"], max_errors, err_msg))
                if state["consecutive_errors"] >= max_errors:
                    _log("too many consecutive errors (%d), releasing lock" % max_errors)
                    rc = 1
                    break
                idx = min(state["consecutive_errors"] - 1, len(schedule) - 1)
                _sleep_interruptible(schedule[idx])
                continue

            if F.wx.is_stale_token(resp):
                F.pause_session("stale_token (-14)")
                state["stale_token"] = True
                state["last_error"] = "stale_token (-14)"
                state["last_err_at"] = int(time.time())
                state["beat_at"] = int(time.time())
                F.save_poller_state(state)
                _log("stale_token (-14) from get_updates")
                rc = 1
                break

            if not F.wx.is_api_ok(resp):
                err_msg = str(resp.get("errmsg") or resp)[:200]
                state["consecutive_errors"] += 1
                state["last_error"] = err_msg
                state["last_err_at"] = int(time.time())
                state["beat_at"] = int(time.time())
                F.save_poller_state(state)
                _log("get_updates api error (%d/%d): %s" % (
                    state["consecutive_errors"], max_errors, err_msg))
                if state["consecutive_errors"] >= max_errors:
                    _log("too many consecutive api errors (%d), releasing lock" % max_errors)
                    rc = 1
                    break
                idx = min(state["consecutive_errors"] - 1, len(schedule) - 1)
                _sleep_interruptible(schedule[idx])
                continue

            # Critical section: persist messages and advance cursor without interruption.
            _IN_CRITICAL = True
            try:
                relevant = F.ingest_response(
                    resp,
                    cur["get_updates_buf"],
                    cur["longpolling_timeout_ms"],
                )
                now_ok = int(time.time())
                if state["consecutive_errors"] > 0:
                    _log("recovered after %d consecutive errors" % state["consecutive_errors"])
                state["polls"] += 1
                state["poll_ok_at"] = now_ok
                state["beat_at"] = now_ok
                state["consecutive_errors"] = 0
                state["last_error"] = ""
                if resp.get("timeout"):
                    state["consecutive_timeouts"] += 1
                else:
                    state["consecutive_timeouts"] = 0
                if relevant:
                    state["ingested"] += len(relevant)
                    _log("ingested %d message(s)" % len(relevant))
                F.save_poller_state(state)
            finally:
                _IN_CRITICAL = False

            if _STOP:
                break

            # Periodic notifyStart keepalive every 30 minutes.
            ns_mid = F.maybe_notify_start(force=False, interval_secs=1800, update_watcher=False)
            if ns_mid.get("stale_token"):
                state["stale_token"] = True
                state["last_error"] = "stale_token (-14) on periodic notifyStart"
                state["beat_at"] = int(time.time())
                F.save_poller_state(state)
                _log("stale_token (-14) on periodic notifyStart")
                rc = 1
                break
            if ns_mid.get("notified_at"):
                state["notified_at"] = int(ns_mid["notified_at"])
                F.save_poller_state(state)

            F.prune_old_media()
    except _PollerStop:
        _log("stopped cleanly on signal")
        rc = 0
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fh.close()
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
    return rc


def cmd_status() -> int:
    now = time.time()
    healthy, reason, pst = F.poller_is_healthy(now=now)
    wst = F.load_watcher_state()
    watcher_locked = F.is_lock_held(F.WATCH_LOCK)
    poller_locked = F.is_lock_held(F.POLLER_LOCK)
    pause_rem = F.session_pause_remaining(now=now)
    pending = F.pending_records(now=now)
    due = F.due_pending(now=now)
    out = {
        "poller_locked": poller_locked,
        "poller_healthy": healthy,
        "poller_reason": reason,
        "poller": pst,
        "watcher_locked": watcher_locked,
        "watcher": wst,
        "stale_token_pause_secs": pause_rem,
        "pending_count": len(pending),
        "due_count": len(due),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if (healthy and pause_rem == 0) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="WeChat ClawBot detached long-poll daemon")
    sub = ap.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="Run the continuous getupdates loop")
    p_run.add_argument("--wait-lock", type=float, default=10.0)
    p_run.add_argument("--max-secs", type=int, default=F.POLLER_MAX_SECS)
    p_run.add_argument("--max-errors", type=int, default=10)
    p_run.add_argument("--term-id", default="")
    p_run.add_argument("--notify-start", action="store_true")
    p_run.add_argument("--max-polls", type=int, default=0)

    p_ens = sub.add_parser("ensure", help="Ensure background poller is running and healthy")
    p_ens.add_argument("--handover", action="store_true")
    p_ens.add_argument("--term-id", default="")

    sub.add_parser("status", help="Inspect poller and watcher health")
    sub.add_parser("stop", help="Stop any running background poller cleanly")

    args = ap.parse_args(argv)
    if args.cmd == "run":
        return run_poller(
            wait_lock=args.wait_lock,
            max_secs=args.max_secs,
            max_errors=args.max_errors,
            term_id=args.term_id,
            notify_start=args.notify_start,
            max_polls=args.max_polls,
        )
    if args.cmd == "ensure":
        res = F.ensure_poller(handover=args.handover, term_id=args.term_id or None)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "stop":
        ok = F.stop_poller()
        print(json.dumps({"ok": ok}, ensure_ascii=False))
        return 0 if ok else 1
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
