#!/usr/bin/env python3
"""Fetch new WeChat ClawBot (iLink) updates into a local queue file.

Designed to run inside a Muse agent turn (a scheduled watch task), where
the custom.weixin-clawbot connector credential is available.

Features:
- Persists get_updates_buf cursor in state.json ONLY after writing
  records to queue.jsonl (crash-safe, no lost messages).
- Persists per-user context_token (with timestamp for 24h reply-window
  awareness) and typing_ticket cache.
- Handles errcode=-14 (stale token) with a 1-hour session guard so the
  watcher does not hammer WeChat when re-login is needed.
- Auto-downloads & AES-128-ECB decrypts inbound images, files, videos,
  voice notes (plus WeChat's built-in voice_item.text transcript), and
  quoted/referenced attachments (inline or by svr_id lookup).
- Script-owned inbox tracking (claims.json + handled.txt) so shift
  handovers never lose unanswered messages.
- 32K bidirectional context (40 msgs / 1000 chars each / 32K total,
  configurable in local.json) including own replies and same-batch
  delta deduplication.
"""
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid

CONNECTOR_BIN = os.environ.get(
    "WX_CONNECTOR_BIN",
    os.path.expanduser("~/workspace/custom-connectors/custom.weixin-clawbot/bin"),
)
if CONNECTOR_BIN not in sys.path:
    sys.path.insert(0, CONNECTOR_BIN)
import wx  # noqa: E402
import wx_crypto  # noqa: E402

BASE = os.environ.get(
    "WX_RELAY_DIR", os.path.expanduser("~/workspace/weixin-relay"))
STATE = os.path.join(BASE, "state.json")
QUEUE = os.path.join(BASE, "queue.jsonl")
QUEUE_LOCK = os.path.join(BASE, "queue.lock")
DROPPED = os.path.join(BASE, "dropped.log")
HANDLED = os.path.join(BASE, "handled.txt")
HANDLED_LOCK = os.path.join(BASE, "handled.lock")
CLAIMS = os.path.join(BASE, "claims.json")
CLAIMS_LOCK = os.path.join(BASE, "claims.lock")
DISPATCH_TIMES = os.path.join(BASE, "dispatch_times.json")
DISPATCH_TIMES_LOCK = os.path.join(BASE, "dispatch_times.lock")
CONTEXT_CURSOR = os.path.join(BASE, "context_cursor.json")
CONTEXT_CURSOR_LOCK = os.path.join(BASE, "context_cursor.lock")
WATCHER_STATE = os.path.join(BASE, "watcher-state.json")
WATCH_LOCK = os.path.join(BASE, "watch.lock")
POLLER_LOCK = os.path.join(BASE, "poller.lock")
POLLER_STATE = os.path.join(BASE, "poller-state.json")
POLLER_LOG = os.path.join(BASE, "poller.log")
CONTEXT_TOKENS = os.path.join(BASE, "context_tokens.json")
TYPING_TICKETS = os.path.join(BASE, "typing_tickets.json")
SESSION_GUARD = os.path.join(BASE, "session_guard.json")
MEDIA_DIR = os.path.join(BASE, "media")


def load_local_config() -> dict:
    """Load local.json (never committed) with env-var overrides."""
    cfg = {}
    for path in (
        os.path.join(BASE, "local.json"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "local.json"),
    ):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cfg.update(json.load(fh))
        except Exception:
            pass
    if os.environ.get("WX_OWNER_IDS"):
        ids = [w.strip() for w in os.environ["WX_OWNER_IDS"].split(",") if w.strip()]
        if ids:
            cfg["owner_ids"] = ids
    if os.environ.get("WX_BASE_URL"):
        cfg["base_url"] = os.environ["WX_BASE_URL"].strip()
    if os.environ.get("WX_CDN_BASE_URL"):
        cfg["cdn_base_url"] = os.environ["WX_CDN_BASE_URL"].strip()
    if os.environ.get("WX_AUTO_DOWNLOAD_MEDIA"):
        cfg["auto_download_media"] = (
            os.environ["WX_AUTO_DOWNLOAD_MEDIA"].strip().lower()
            in ("1", "true", "yes", "on")
        )
    return cfg


_CONFIG = load_local_config()


def _cfg_int(name: str, default: int) -> int:
    try:
        return int(_CONFIG.get(name, default))
    except (TypeError, ValueError):
        return default


BASE_URL = (_CONFIG.get("base_url") or wx.DEFAULT_BASE_URL).strip().rstrip("/")
CDN_BASE_URL = (_CONFIG.get("cdn_base_url") or wx.DEFAULT_CDN_BASE_URL).strip().rstrip("/")
BOT_NAME = str(_CONFIG.get("bot_name") or "assistant").strip()
OWNER_IDS = {
    str(x).strip() for x in _CONFIG.get("owner_ids", ()) if str(x).strip()
}

CLAIM_TTL = _cfg_int("claim_ttl_secs", 600)
WORKING_TTL = _cfg_int("working_ttl_secs", 3600)
PENDING_MAX_AGE = _cfg_int("pending_max_age_secs", 86400)

CONTEXT_N = _cfg_int("context_messages", 40)
CONTEXT_ITEM_CHARS = _cfg_int("context_item_chars", 1000)
CONTEXT_MAX_CHARS = _cfg_int("context_max_chars", 32768)
FOLLOWUP_CONTEXT_N = _cfg_int("followup_context_messages", 6)
FOLLOWUP_CONTEXT_MAX_CHARS = _cfg_int("followup_context_max_chars", 4096)
FOLLOWUP_CONTEXT_TTL = _cfg_int("followup_context_ttl_secs", 1800)
WATCHDOG_THRESHOLD_SECS = _cfg_int("watchdog_threshold_secs", 150)

AUTO_DOWNLOAD_MEDIA = bool(_CONFIG.get("auto_download_media", True))
MEDIA_MAX_BYTES = _cfg_int("media_max_bytes", 50 * 1024 * 1024)
MEDIA_RETAIN_DAYS = _cfg_int("media_retain_days", 14)
TYPING_TICKET_TTL = _cfg_int("typing_ticket_ttl_secs", 20 * 3600)
SESSION_PAUSE_SECS = _cfg_int("stale_token_pause_secs", 3600)
HANDOVER_SECS = _cfg_int("handover_secs", 35 * 60)
BETWEEN_SLICES_GRACE_SECS = _cfg_int("between_slices_grace_secs", 45)
DISPATCH_GRACE_SECS = _cfg_int("dispatch_grace_secs", 180)
POLLER_STALE_SECS = _cfg_int("poller_stale_secs", 90)
POLLER_MAX_SECS = _cfg_int("poller_max_secs", 7200)
REPLY_WINDOW_SECS = 24 * 3600

_LAST_MEDIA_PRUNE = 0.0

_MEDIA_DEFAULT_EXT = {
    "image": ".jpg",
    "video": ".mp4",
    "voice": ".silk",
    "file": "",
}


@contextlib.contextmanager
def _file_lock(lock_path: str):
    """Short exclusive advisory lock protecting concurrent multi-process file writes."""
    os.makedirs(os.path.dirname(lock_path) or BASE, exist_ok=True)
    fh = open(lock_path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield fh
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except Exception:
            pass
        fh.close()


def is_lock_held(lock_path: str) -> bool:
    """Return True iff another process currently holds an exclusive flock on lock_path."""
    if not os.path.exists(lock_path):
        return False
    fh = None
    try:
        fh = open(lock_path, "a+")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass


def _read_lock_pid(lock_path: str) -> int:
    try:
        with open(lock_path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        return int(raw) if raw else 0
    except Exception:
        return 0


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _atomic_write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or BASE, exist_ok=True)
    tmp = "%s.tmp.%d.%s" % (path, os.getpid(), uuid.uuid4().hex[:6])
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# --- Sync cursor & session guard ---------------------------------------

def load_state() -> dict:
    st = _read_json(STATE)
    return {
        "get_updates_buf": str(st.get("get_updates_buf") or ""),
        "longpolling_timeout_ms": int(st.get("longpolling_timeout_ms") or 35000),
    }


def save_state(get_updates_buf: str, longpolling_timeout_ms: int = 35000) -> None:
    _atomic_write_json(STATE, {
        "get_updates_buf": get_updates_buf or "",
        "longpolling_timeout_ms": int(longpolling_timeout_ms or 35000),
    })


def pause_session(reason: str = "stale_token (-14)", now: float = None) -> int:
    now = time.time() if now is None else now
    until = int(now + SESSION_PAUSE_SECS)
    try:
        _atomic_write_json(SESSION_GUARD, {"pause_until": until, "reason": reason})
    except Exception:
        pass
    return until


def session_pause_remaining(now: float = None) -> int:
    now = time.time() if now is None else now
    st = _read_json(SESSION_GUARD)
    until = st.get("pause_until")
    if isinstance(until, (int, float)) and until > now:
        return int(until - now)
    return 0


def clear_session_pause() -> None:
    try:
        if os.path.exists(SESSION_GUARD):
            os.unlink(SESSION_GUARD)
    except OSError:
        pass


# --- context_token & typing_ticket stores ------------------------------

def save_context_token(user_id: str, token: str, now: float = None) -> None:
    if not user_id or not token:
        return
    now = int(time.time() if now is None else now)
    store = _read_json(CONTEXT_TOKENS)
    store[user_id] = {"token": token, "updated_at": now}
    try:
        _atomic_write_json(CONTEXT_TOKENS, store)
    except Exception:
        pass


def get_context_token_info(user_id: str) -> dict:
    if not user_id:
        return {}
    entry = _read_json(CONTEXT_TOKENS).get(user_id)
    if isinstance(entry, str):
        return {"token": entry, "updated_at": None}
    return entry if isinstance(entry, dict) else {}


def get_context_token(user_id: str) -> str:
    return str(get_context_token_info(user_id).get("token") or "")


def get_or_fetch_typing_ticket(user_id: str, context_token: str = "",
                               now: float = None) -> str:
    if not user_id:
        return ""
    now = time.time() if now is None else now
    store = _read_json(TYPING_TICKETS)
    entry = store.get(user_id)
    if isinstance(entry, dict):
        fetched = entry.get("fetched_at", 0)
        ticket = entry.get("ticket", "")
        if ticket and isinstance(fetched, (int, float)) and (now - fetched) < TYPING_TICKET_TTL:
            return ticket
    try:
        res = wx.get_config(user_id, context_token=context_token or get_context_token(user_id),
                            base_url=BASE_URL)
        if res.get("ok") and res.get("typing_ticket"):
            ticket = res["typing_ticket"]
            store[user_id] = {"ticket": ticket, "fetched_at": int(now)}
            try:
                _atomic_write_json(TYPING_TICKETS, store)
            except Exception:
                pass
            return ticket
    except Exception:
        pass
    return ""


# --- Queue, inbox, claims, heartbeat -----------------------------------

def record_key(record: dict):
    uid = record.get("from_user_id")
    mid = record.get("message_id")
    if not uid or not mid:
        return None
    return "%s:%s" % (uid, mid)


def load_handled() -> set:
    try:
        with open(HANDLED, "r", encoding="utf-8") as fh:
            return {line.strip() for line in fh if line.strip()}
    except Exception:
        return set()


def mark_handled(key: str) -> None:
    if not key:
        return
    with _file_lock(HANDLED_LOCK):
        if key in load_handled():
            return
        os.makedirs(BASE, exist_ok=True)
        with open(HANDLED, "a", encoding="utf-8") as fh:
            fh.write(key + "\n")


def load_claims() -> dict:
    return _read_json(CLAIMS)


def claim(keys, ttl: int = None, now: float = None) -> None:
    keys = [k for k in keys if k]
    if not keys:
        return
    now = time.time() if now is None else now
    ttl = CLAIM_TTL if ttl is None else ttl
    try:
        with _file_lock(CLAIMS_LOCK):
            claims = {
                k: v for k, v in load_claims().items()
                if isinstance(v, (int, float)) and v > now - 86400
            }
            for key in keys:
                claims[key] = now + ttl
            _atomic_write_json(CLAIMS, claims)
    except Exception:
        pass


def load_dispatch_times() -> dict:
    return _read_json(DISPATCH_TIMES)


def record_dispatch(keys, now: float = None, term_id: str = None) -> None:
    """Record when message keys were dispatched to the Muse agent.

    Preserves ``first_at`` so reply latency logs can cleanly separate
    queue/handover wait (pulled_at -> first_at) from agent execution time
    (first_at -> reply_at), while counting redeliveries via ``count``.
    """
    keys = [k for k in keys if k]
    if not keys:
        return
    now = time.time() if now is None else now
    if not term_id:
        ws = load_watcher_state()
        tid = ws.get("term_id")
        if isinstance(tid, str) and tid:
            term_id = tid
    try:
        with _file_lock(DISPATCH_TIMES_LOCK):
            data = {}
            for k, v in load_dispatch_times().items():
                if not isinstance(v, dict):
                    continue
                last_at = v.get("last_at") or v.get("first_at")
                if isinstance(last_at, (int, float)) and last_at > now - 86400:
                    data[k] = v
            ts = int(now)
            for key in keys:
                prev = data.get(key)
                if isinstance(prev, dict) and isinstance(prev.get("first_at"), (int, float)):
                    entry = {
                        "first_at": int(prev["first_at"]),
                        "last_at": ts,
                        "count": int(prev.get("count") or 1) + 1,
                    }
                else:
                    entry = {
                        "first_at": ts,
                        "last_at": ts,
                        "count": 1,
                    }
                if term_id:
                    entry["term_id"] = str(term_id)
                data[key] = entry
            _atomic_write_json(DISPATCH_TIMES, data)
    except Exception:
        pass


def get_dispatch_info(key: str) -> dict:
    if not key:
        return {}
    val = load_dispatch_times().get(key)
    return val if isinstance(val, dict) else {}


def load_watcher_state() -> dict:
    return _read_json(WATCHER_STATE)


def beat(new_term: bool = False, now: float = None,
         notified_at: int = None, status: str = None,
         pid: int = None) -> dict:
    now = time.time() if now is None else now
    prev = load_watcher_state()
    started = prev.get("started_at")
    term_id = prev.get("term_id")
    if (new_term or isinstance(started, bool)
            or not isinstance(started, (int, float))):
        started = now
        term_id = "%d-%s" % (int(now), uuid.uuid4().hex[:8])
    elif not isinstance(term_id, str) or not term_id:
        term_id = "%d-%s" % (int(started), uuid.uuid4().hex[:8])
    state = {
        "started_at": int(started),
        "beat_at": int(now),
        "term_id": term_id,
    }
    if status is not None:
        state["status"] = str(status)
    elif isinstance(prev.get("status"), str) and prev.get("status"):
        state["status"] = prev["status"]
    if pid is not None:
        state["pid"] = int(pid)
    elif isinstance(prev.get("pid"), int) and not isinstance(prev.get("pid"), bool):
        state["pid"] = prev["pid"]
    prev_notified = prev.get("notified_at")
    if notified_at is not None:
        state["notified_at"] = int(notified_at)
    elif isinstance(prev_notified, (int, float)) and not isinstance(prev_notified, bool):
        state["notified_at"] = int(prev_notified)
    try:
        _atomic_write_json(WATCHER_STATE, state)
    except Exception:
        pass
    return state


def load_poller_state() -> dict:
    return _read_json(POLLER_STATE)


def save_poller_state(data: dict) -> dict:
    try:
        _atomic_write_json(POLLER_STATE, data)
    except Exception:
        pass
    return data


def _last_notified_at() -> float:
    best = 0.0
    for st in (load_watcher_state(), load_poller_state()):
        val = st.get("notified_at")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > best:
            best = float(val)
    return best


def maybe_notify_start(force: bool = False, interval_secs: int = 1800,
                       now: float = None, update_watcher: bool = True) -> dict:
    """Announce online status to WeChat (ilink/bot/msg/notifystart) on startup/periodically."""
    now = time.time() if now is None else now
    last = _last_notified_at()
    if not force and last > 0 and (now - last) < interval_secs:
        return {"ok": True, "skipped": True}
    try:
        res = wx.notify_start(base_url=BASE_URL)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}
    raw = res.get("raw") if isinstance(res, dict) and isinstance(res.get("raw"), dict) else {}
    stale = bool((isinstance(res, dict) and res.get("stale_token"))
                 or wx.is_stale_token(raw))
    if stale:
        pause_session("stale_token (-14)", now=now)
        return {"ok": False, "stale_token": True, "raw": raw}
    if isinstance(res, dict) and res.get("ok"):
        if update_watcher:
            beat(now=now, notified_at=int(now))
        return {"ok": True, "notified_at": int(now), "raw": raw}
    return {"ok": False, "raw": raw}


def poller_script_path() -> str:
    override = os.environ.get("WX_POLLER_SCRIPT", "").strip()
    if override:
        return override
    return os.path.join(BASE, "poller.py")


def poller_is_healthy(now: float = None, term_id: str = None,
                      require_term: bool = False) -> tuple:
    """Check whether a detached poller.py currently holds poller.lock and is healthy.

    Returns (healthy: bool, reason: str, state: dict).
    """
    now = time.time() if now is None else now
    st = load_poller_state()
    if not is_lock_held(POLLER_LOCK):
        return False, "not_running", st
    if st.get("stale_token"):
        return False, "stale_token", st
    if require_term and term_id and st.get("term_id") != term_id:
        return False, "old_term", st
    try:
        consec = int(st.get("consecutive_errors") or 0)
    except (TypeError, ValueError):
        consec = 0
    if consec >= 3:
        return False, "consecutive_errors=%d" % consec, st
    started = st.get("started_at") or 0
    poll_ok = st.get("poll_ok_at") or 0
    beat_at = st.get("beat_at") or 0
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        started = 0
    if not isinstance(poll_ok, (int, float)) or isinstance(poll_ok, bool):
        poll_ok = 0
    if not isinstance(beat_at, (int, float)) or isinstance(beat_at, bool):
        beat_at = 0
    stale_limit = max(60, POLLER_STALE_SECS)
    if poll_ok > 0:
        if (now - poll_ok) > stale_limit:
            return False, "poll_stale=%ds" % int(now - poll_ok), st
    else:
        # Newly started poller is allowed one full long-poll window before first ok.
        if started > 0 and (now - started) > stale_limit:
            return False, "never_ok=%ds" % int(now - started), st
        if beat_at > 0 and (now - beat_at) > stale_limit:
            return False, "beat_stale=%ds" % int(now - beat_at), st
    return True, "alive", st


def stop_poller(timeout_secs: float = 5.0, force_kill: bool = True) -> bool:
    """Ask any running poller.py to exit cleanly so poller.lock is released."""
    if not is_lock_held(POLLER_LOCK):
        return True
    st = load_poller_state()
    candidates = []
    for pid in (_read_lock_pid(POLLER_LOCK), st.get("pid")):
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 and pid != os.getpid():
            if pid not in candidates:
                candidates.append(pid)
    for pid in candidates:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + max(0.2, timeout_secs)
    while time.time() < deadline:
        if not is_lock_held(POLLER_LOCK):
            return True
        time.sleep(0.05)
    if not force_kill:
        return not is_lock_held(POLLER_LOCK)
    # Escalate only if an unhealthy poller is completely wedged.
    for pid in candidates:
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    kill_deadline = time.time() + 0.5
    while time.time() < kill_deadline:
        if not is_lock_held(POLLER_LOCK):
            return True
        time.sleep(0.05)
    return not is_lock_held(POLLER_LOCK)


def spawn_poller(wait_lock: int = 10, max_secs: int = None,
                 term_id: str = None, notify_start: bool = False):
    """Launch detached poller.py in the background, inheriting current env."""
    script = poller_script_path()
    if not os.path.isfile(script):
        return None
    max_secs = POLLER_MAX_SECS if max_secs is None else max_secs
    cmd = [
        sys.executable, script, "run",
        "--wait-lock", str(int(wait_lock)),
        "--max-secs", str(int(max_secs)),
    ]
    if term_id:
        cmd += ["--term-id", str(term_id)]
    if notify_start:
        cmd += ["--notify-start"]
    env = os.environ.copy()
    env["WX_RELAY_DIR"] = BASE
    env["WX_CONNECTOR_BIN"] = CONNECTOR_BIN
    os.makedirs(BASE, exist_ok=True)
    return subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
        env=env,
    )


def ensure_poller(handover: bool = False, term_id: str = None,
                  startup_wait: float = 2.0) -> dict:
    """Ensure exactly one healthy background poller.py is holding poller.lock."""
    rem = session_pause_remaining()
    if rem > 0:
        return {"ok": False, "stale_token": True, "pause_remaining": rem}
    if os.environ.get("WX_POLLER_MODE", "").strip().lower() == "inline":
        return {"ok": False, "disabled": True, "reason": "inline_mode"}
    healthy, reason, st = poller_is_healthy(
        term_id=term_id, require_term=bool(handover and term_id)
    )
    if healthy:
        return {"ok": True, "action": "alive", "pid": st.get("pid"), "state": st}
    if reason == "stale_token":
        return {"ok": False, "stale_token": True, "state": st}

    action = "started"
    wait_lock = 10
    if is_lock_held(POLLER_LOCK):
        if reason == "old_term":
            action = "handover"
            # Graceful handover: never SIGKILL a healthy poller mid-download;
            # let the new poller queue on poller.lock if the old one is mid-ingest.
            stop_poller(timeout_secs=2.0, force_kill=False)
            wait_lock = 30
        else:
            action = "restarted"
            stop_poller(timeout_secs=5.0, force_kill=True)

    proc = None
    try:
        proc = spawn_poller(
            wait_lock=wait_lock,
            term_id=term_id,
            notify_start=(action in ("started", "handover")),
        )
    except Exception as exc:
        return {"ok": False, "error": "spawn failed: %s" % str(exc)[:180]}
    if proc is None:
        return {"ok": False, "error": "poller.py not found"}

    deadline = time.time() + max(0.3, startup_wait)
    while time.time() < deadline:
        if session_pause_remaining() > 0:
            return {"ok": False, "stale_token": True}
        st_now = load_poller_state()
        if st_now.get("stale_token"):
            return {"ok": False, "stale_token": True, "state": st_now}
        if is_lock_held(POLLER_LOCK):
            pid_now = _read_lock_pid(POLLER_LOCK) or st_now.get("pid") or proc.pid
            if pid_now == proc.pid or not handover:
                return {"ok": True, "action": action, "pid": pid_now, "state": st_now}
        if proc.poll() is not None:
            st_now = load_poller_state()
            if st_now.get("stale_token") or session_pause_remaining() > 0:
                return {"ok": False, "stale_token": True, "state": st_now}
            return {
                "ok": False,
                "error": st_now.get("last_error") or ("poller exited rc=%s" % proc.returncode),
                "state": st_now,
            }
        time.sleep(0.05)

    if is_lock_held(POLLER_LOCK):
        st_now = load_poller_state()
        return {"ok": True, "action": action, "pid": st_now.get("pid") or proc.pid, "state": st_now}
    return {"ok": False, "error": "poller failed to acquire poller.lock in time"}


def queue_records(limit: int = 5000) -> list:
    try:
        with open(QUEUE, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-limit:]
    except Exception:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def find_record(key: str):
    found = None
    for rec in queue_records():
        if record_key(rec) == key:
            found = rec
    return found


def find_by_message_id(user_id: str, message_id: str):
    """Look up a previously stored message (incoming or own reply) by svr_id."""
    if not message_id:
        return None
    mid_s = str(message_id).strip()
    found = None
    for rec in queue_records():
        if rec.get("from_user_id") != user_id and rec.get("chat_id") != user_id:
            continue
        if str(rec.get("message_id") or "") == mid_s:
            found = rec
    return found


def seen_message_keys(limit: int = 2000) -> set:
    keys = set()
    for rec in queue_records(limit=limit):
        if rec.get("kind") == "message":
            k = record_key(rec)
            if k:
                keys.add(k)
    return keys


def pending_records(now: float = None) -> list:
    now = time.time() if now is None else now
    handled = load_handled()
    by_key = {}
    for rec in queue_records():
        if not rec.get("wake"):
            continue
        if rec.get("kind") != "message":
            continue
        key = record_key(rec)
        if not key or key in handled:
            continue
        date = rec.get("date")
        if isinstance(date, (int, float)) and now - date > PENDING_MAX_AGE:
            continue
        by_key[key] = rec
    return list(by_key.values())


def due_pending(now: float = None) -> list:
    now = time.time() if now is None else now
    claims = load_claims()
    out = []
    for rec in pending_records(now):
        expires = claims.get(record_key(rec))
        if isinstance(expires, (int, float)) and expires > now:
            continue
        out.append(rec)
    return out


# --- Media extraction & decryption -------------------------------------

def _clean_dict(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None and v != ""}


def _extract_media_from_item(item: dict):
    """Normalize one Weixin MessageItem into an attachment dict, or None."""
    if not isinstance(item, dict):
        return None
    itype = item.get("type")
    if itype == wx.ITEM_IMAGE:
        img = item.get("image_item") or {}
        media = img.get("media") or {}
        if not media.get("encrypt_query_param") and not media.get("full_url"):
            return None
        return _clean_dict({
            "type": "image",
            "encrypt_query_param": media.get("encrypt_query_param"),
            "full_url": media.get("full_url"),
            "aes_key": media.get("aes_key"),
            "aes_key_hex": img.get("aeskey"),
            "file_size": img.get("hd_size") or img.get("mid_size"),
            "width": img.get("thumb_width"),
            "height": img.get("thumb_height"),
        })
    if itype == wx.ITEM_FILE:
        fi = item.get("file_item") or {}
        media = fi.get("media") or {}
        if not media.get("encrypt_query_param") and not media.get("full_url"):
            return None
        fsize = None
        if fi.get("len") is not None:
            try:
                fsize = int(fi["len"])
            except (TypeError, ValueError):
                pass
        return _clean_dict({
            "type": "file",
            "file_name": fi.get("file_name"),
            "file_size": fsize,
            "md5": fi.get("md5"),
            "encrypt_query_param": media.get("encrypt_query_param"),
            "full_url": media.get("full_url"),
            "aes_key": media.get("aes_key"),
        })
    if itype == wx.ITEM_VIDEO:
        vi = item.get("video_item") or {}
        media = vi.get("media") or {}
        if not media.get("encrypt_query_param") and not media.get("full_url"):
            return None
        thumb = vi.get("thumb_media") or {}
        return _clean_dict({
            "type": "video",
            "file_size": vi.get("video_size"),
            "duration": vi.get("play_length"),
            "width": vi.get("thumb_width"),
            "height": vi.get("thumb_height"),
            "encrypt_query_param": media.get("encrypt_query_param"),
            "full_url": media.get("full_url"),
            "aes_key": media.get("aes_key"),
            "thumb_encrypt_query_param": thumb.get("encrypt_query_param"),
            "thumb_full_url": thumb.get("full_url"),
            "thumb_aes_key": thumb.get("aes_key"),
        })
    if itype == wx.ITEM_VOICE:
        vo = item.get("voice_item") or {}
        media = vo.get("media") or {}
        dur = None
        if isinstance(vo.get("playtime"), (int, float)):
            dur = round(vo["playtime"] / 1000.0, 1)
        if not media.get("encrypt_query_param") and not media.get("full_url") and not vo.get("text"):
            return None
        return _clean_dict({
            "type": "voice",
            "duration": dur,
            "encode_type": vo.get("encode_type"),
            "sample_rate": vo.get("sample_rate"),
            "voice_text": vo.get("text"),
            "encrypt_query_param": media.get("encrypt_query_param"),
            "full_url": media.get("full_url"),
            "aes_key": media.get("aes_key"),
        })
    return None


def _get_message_id(msg: dict) -> str:
    top = msg.get("message_id")
    if top is not None and str(top).strip():
        return str(top).strip()
    for item in msg.get("item_list") or ():
        mid = item.get("msg_id")
        if mid is not None and str(mid).strip():
            return str(mid).strip()
    return "seq_%s_%s" % (msg.get("seq", 0), msg.get("create_time_ms", int(time.time() * 1000)))


def compact(msg: dict) -> dict:
    """Convert one WeixinMessage from getupdates into a compact queue record."""
    from_uid = str(msg.get("from_user_id") or "").strip()
    mid = _get_message_id(msg)
    ts_ms = msg.get("create_time_ms")
    date_s = int(ts_ms // 1000) if isinstance(ts_ms, (int, float)) and ts_ms > 0 else int(time.time())
    items = msg.get("item_list") or []

    texts = []
    voice_texts = []
    media = []
    ref_info = None
    ref_media = []

    for item in items:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == wx.ITEM_TEXT:
            t = (item.get("text_item") or {}).get("text")
            if t is not None and str(t) != "":
                texts.append(str(t))
        elif itype == wx.ITEM_VOICE:
            vt = (item.get("voice_item") or {}).get("text")
            if vt:
                voice_texts.append(str(vt))
        m = _extract_media_from_item(item)
        if m:
            media.append(m)

        ref = item.get("ref_msg")
        if isinstance(ref, dict) and ref_info is None:
            ref_info = ref
            inline_item = ref.get("message_item")
            if isinstance(inline_item, dict):
                rm = _extract_media_from_item(inline_item)
                if rm:
                    ref_media.append(rm)

    body = "\n".join(texts).strip()
    if not body and voice_texts:
        body = "\n".join(voice_texts).strip()

    record = {
        "kind": "message",
        "message_id": mid,
        "seq": msg.get("seq"),
        "date": date_s,
        "chat_id": from_uid,
        "from_user_id": from_uid,
        "message_type": msg.get("message_type"),
        "text": body,
        "context_token": msg.get("context_token") or "",
    }
    if voice_texts:
        record["voice_transcript"] = "\n".join(voice_texts)
    if media:
        record["media"] = media

    # Quote / reference handling (inline content OR svr_id lookup in queue)
    if ref_info:
        ref_svr_id = str(
            ref_info.get("svr_id")
            or (ref_info.get("message_item") or {}).get("msg_id")
            or ""
        ).strip()
        if ref_svr_id:
            record["reply_to_id"] = ref_svr_id
        parts = []
        if (ref_info.get("title") or "").strip():
            parts.append(str(ref_info["title"]).strip())
        inline_item = ref_info.get("message_item")
        if isinstance(inline_item, dict):
            if inline_item.get("type") == wx.ITEM_TEXT:
                rt = (inline_item.get("text_item") or {}).get("text")
                if rt:
                    parts.append(str(rt))
            elif inline_item.get("type") == wx.ITEM_VOICE:
                rvt = (inline_item.get("voice_item") or {}).get("text")
                if rvt:
                    parts.append(str(rvt))
        if parts:
            record["reply_to_text"] = " | ".join(parts)
        if ref_media:
            record["reply_to_media"] = ref_media
        elif ref_svr_id and not parts:
            # Newer WeChat clients omit inline quote body; resolve via local queue.
            cached = find_by_message_id(from_uid, ref_svr_id)
            if cached:
                if cached.get("text"):
                    record["reply_to_text"] = cached["text"]
                if cached.get("media"):
                    record["reply_to_media"] = [dict(x) for x in cached["media"]]

    return record


def is_dropped(record: dict) -> bool:
    """Drop non-USER echoes and messages from non-owner WeChat IDs."""
    mtype = record.get("message_type")
    if mtype is not None and mtype != wx.MSG_TYPE_USER:
        return True
    if not OWNER_IDS:
        return False
    return record.get("from_user_id") not in OWNER_IDS


def _preferred_media_name(record: dict, item: dict, idx: int,
                          tag: str = "") -> str:
    mid = re.sub(r"[^A-Za-z0-9_-]", "_", str(record.get("message_id") or "0"))[:32]
    prefix = "wx_%s" % mid
    if tag:
        prefix += "_" + tag
    if idx > 0:
        prefix += "_%d" % idx
    orig = item.get("file_name")
    if orig:
        return "%s_%s" % (prefix, orig)
    mtype = item.get("type") or "file"
    ext = _MEDIA_DEFAULT_EXT.get(mtype, "")
    return "%s_%s%s" % (prefix, mtype, ext)


def prune_old_media(now: float = None, force: bool = False) -> None:
    global _LAST_MEDIA_PRUNE
    if MEDIA_RETAIN_DAYS <= 0:
        return
    now = time.time() if now is None else now
    if not force and (now - _LAST_MEDIA_PRUNE) < 3600:
        return
    _LAST_MEDIA_PRUNE = now
    cutoff = now - MEDIA_RETAIN_DAYS * 86400
    try:
        for entry in os.scandir(MEDIA_DIR):
            if not entry.is_file() or ".tmp." in entry.name:
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
            except OSError:
                pass
    except OSError:
        pass


def _resolve_item_aes_key(item: dict):
    """Resolve raw 16-byte AES key (or None) for an inbound media descriptor."""
    mtype = item.get("type")
    if mtype == "image":
        hex_k = (item.get("aes_key_hex") or "").strip()
        if hex_k:
            return bytes.fromhex(hex_k)
        if item.get("aes_key"):
            return wx_crypto.parse_aes_key(item["aes_key"])
        return None
    if item.get("aes_key"):
        return wx_crypto.parse_aes_key(item["aes_key"])
    return None


def _download_one_item(record: dict, item: dict, idx: int,
                       tag: str = "") -> None:
    if item.get("local_path") and os.path.isfile(item["local_path"]):
        return
    full_url = item.get("full_url") or ""
    ep = item.get("encrypt_query_param") or ""
    if not full_url and not ep:
        return
    size = item.get("file_size")
    too_large = (MEDIA_MAX_BYTES > 0 and isinstance(size, int)
                 and size > MEDIA_MAX_BYTES)
    if too_large:
        item["download_error"] = (
            "file too large (%.1f MB > %.0f MB limit)"
            % (size / (1024.0 * 1024.0), MEDIA_MAX_BYTES / (1024.0 * 1024.0))
        )
    else:
        try:
            key = _resolve_item_aes_key(item)
        except Exception as exc:
            item["download_error"] = "invalid aes_key: %s" % exc
            return
        name = _preferred_media_name(record, item, idx, tag=tag)
        default_ext = _MEDIA_DEFAULT_EXT.get(item.get("type") or "", "")
        try:
            res = wx.download_cdn_media(
                encrypted_query_param=ep,
                aes_key=key,
                full_url=full_url,
                cdn_base_url=CDN_BASE_URL,
                dest_dir=MEDIA_DIR,
                filename=name,
                default_ext=default_ext,
                max_bytes=MEDIA_MAX_BYTES,
            )
        except Exception as exc:
            res = {"ok": False, "description": str(exc)}
        if res.get("ok"):
            r = res.get("result") or {}
            if r.get("local_path"):
                item["local_path"] = r["local_path"]
            if item.get("file_size") is None and r.get("file_size") is not None:
                item["file_size"] = r["file_size"]
            return
        item["download_error"] = str(res.get("description") or "download failed")[:200]

    # Best-effort video thumbnail download when main video failed/oversized.
    t_ep = item.get("thumb_encrypt_query_param") or ""
    t_url = item.get("thumb_full_url") or ""
    t_aes = item.get("thumb_aes_key") or None
    if (t_ep or t_url) and not item.get("thumbnail_local_path"):
        tname = _preferred_media_name(
            record, {"type": "image"}, idx,
            tag=(tag + "_thumb" if tag else "thumb"),
        )
        try:
            tres = wx.download_cdn_media(
                encrypted_query_param=t_ep,
                aes_key=t_aes,
                full_url=t_url,
                cdn_base_url=CDN_BASE_URL,
                dest_dir=MEDIA_DIR,
                filename=tname,
                default_ext=".jpg",
                max_bytes=MEDIA_MAX_BYTES,
            )
            if tres.get("ok") and (tres.get("result") or {}).get("local_path"):
                item["thumbnail_local_path"] = tres["result"]["local_path"]
        except Exception:
            pass


def download_record_media(record: dict) -> None:
    if not AUTO_DOWNLOAD_MEDIA:
        return
    media = record.get("media") or []
    reply_media = record.get("reply_to_media") or []
    if not media and not reply_media:
        return
    prune_old_media()
    for idx, item in enumerate(media):
        _download_one_item(record, item, idx, tag="")
    for idx, item in enumerate(reply_media):
        _download_one_item(record, item, idx, tag="reply")


# --- Typing keeper & stuck watchdog spawns -----------------------------

def signal_typing(record: dict) -> None:
    key = record_key(record)
    uid = record.get("from_user_id")
    if not key or not uid:
        return
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE, "typing_keeper.py"), uid, key],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
    except Exception:
        pass


def signal_watchdog(record: dict) -> None:
    key = record_key(record)
    uid = record.get("from_user_id")
    if not key or not uid:
        return
    try:
        subprocess.Popen(
            [
                sys.executable,
                os.path.join(BASE, "stuck_watchdog.py"),
                uid,
                key,
                "--threshold",
                str(max(30, int(WATCHDOG_THRESHOLD_SECS))),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
    except Exception:
        pass


# --- Bidirectional 32K context & digest --------------------------------

def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _public_media_view(item: dict) -> dict:
    """Compact media view for agent digest/context (hides raw CDN crypto params once downloaded)."""
    keep = ("type", "file_name", "file_size", "duration", "width", "height",
            "voice_text", "local_path", "thumbnail_local_path", "download_error")
    out = {k: item[k] for k in keep if item.get(k) is not None}
    if not out.get("local_path"):
        for k in ("full_url", "encrypt_query_param", "aes_key", "aes_key_hex"):
            if item.get(k) is not None:
                out[k] = item[k]
    return out


def _append_queue_line(entry: dict) -> None:
    os.makedirs(BASE, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _file_lock(QUEUE_LOCK):
        with open(QUEUE, "a", encoding="utf-8") as qf:
            qf.write(line)


def record_bot_reply(user_id: str, reply_to_message_id: str, text: str,
                     sent_ids: list = None, interim: bool = False) -> None:
    """Record this bot's own outgoing reply into queue.jsonl for 32K context."""
    now = int(time.time())
    mid = None
    if sent_ids:
        for sid in sent_ids:
            if sid is not None and str(sid).strip():
                mid = str(sid).strip()
                break
    if not mid:
        mid = "reply_%d" % int(time.time() * 1000)
    entry = {
        "kind": "bot_reply",
        "message_id": mid,
        "date": now,
        "pulled_at": now,
        "chat_id": user_id,
        "from_user_id": user_id,
        "from_name": BOT_NAME,
        "from_self": True,
        "text": text,
        "reply_to_id": reply_to_message_id,
        "interim": bool(interim),
        "wake": False,
    }
    try:
        _append_queue_line(entry)
    except Exception:
        pass


def _trim_context_budget(entries: list, max_chars: int) -> list:
    if not entries or max_chars <= 0:
        return entries
    kept = []
    used = 0
    for entry in reversed(entries):
        size = len(json.dumps(entry, ensure_ascii=False))
        if kept and used + size > max_chars:
            break
        kept.append(entry)
        used += size
    kept.reverse()
    return kept


def _format_context_entry(rec: dict, item_chars: int,
                          include_meta: bool = False) -> dict:
    is_self = bool(rec.get("from_self") or rec.get("kind") == "bot_reply")
    entry = {"from": (rec.get("from_name") or BOT_NAME) if is_self else rec.get("from_user_id")}
    if is_self:
        entry["self"] = True
    if include_meta:
        if rec.get("message_id"):
            entry["message_id"] = rec["message_id"]
        ts = rec.get("date") or rec.get("pulled_at")
        if isinstance(ts, (int, float)):
            entry["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    if rec.get("text"):
        entry["text"] = _clip(rec["text"], item_chars) if item_chars > 0 else rec["text"]
    if rec.get("media"):
        entry["media"] = [_public_media_view(m) for m in rec["media"]]
    return entry


def recent_context(record: dict, limit: int = None,
                   item_chars: int = None, max_chars: int = None,
                   since_message_id: str = None) -> list:
    """Earlier messages of this WeChat DM (incoming + own replies), oldest first."""
    limit = CONTEXT_N if limit is None else limit
    item_chars = CONTEXT_ITEM_CHARS if item_chars is None else item_chars
    max_chars = CONTEXT_MAX_CHARS if max_chars is None else max_chars
    chat_id = record.get("chat_id") or record.get("from_user_id")
    target_mid = str(record.get("message_id") or "")
    if limit <= 0 or not chat_id:
        return []
    seen = {}
    after_since = since_message_id is None
    for rec in queue_records():
        rcid = rec.get("chat_id") or rec.get("from_user_id")
        rmid = str(rec.get("message_id") or "")
        if rec.get("kind") != "bot_reply" and rcid == chat_id and target_mid and rmid == target_mid:
            break
        if not after_since:
            if rec.get("kind") != "bot_reply" and rcid == chat_id and rmid == str(since_message_id):
                after_since = True
            else:
                continue
        if rcid != chat_id:
            continue
        if rec.get("kind") not in ("message", "bot_reply"):
            continue
        if not rmid:
            continue
        if not rec.get("text") and not rec.get("media"):
            continue
        dedup_key = (rec.get("kind") == "bot_reply", rmid)
        seen.pop(dedup_key, None)
        seen[dedup_key] = _format_context_entry(rec, item_chars)
    candidates = list(seen.values())[-limit:]
    return _trim_context_budget(candidates, max_chars)


def chat_history(user_id: str, limit: int = 80, item_chars: int = 2000,
                 max_chars: int = 65536) -> list:
    """Deep on-demand history for one WeChat DM (incoming + own replies)."""
    if limit <= 0:
        return []
    seen = {}
    for rec in queue_records(limit=10000):
        rcid = rec.get("chat_id") or rec.get("from_user_id")
        if user_id and rcid != user_id:
            continue
        if rec.get("kind") not in ("message", "bot_reply"):
            continue
        rmid = str(rec.get("message_id") or "")
        if not rmid or (not rec.get("text") and not rec.get("media")):
            continue
        dedup_key = (rec.get("kind") == "bot_reply", rmid)
        seen.pop(dedup_key, None)
        seen[dedup_key] = _format_context_entry(rec, item_chars, include_meta=True)
    candidates = list(seen.values())[-limit:]
    return _trim_context_budget(candidates, max_chars)


def _load_context_cursor() -> dict:
    return _read_json(CONTEXT_CURSOR)


def _is_same_term_followup(user_id: str, term_id: str, now: float) -> bool:
    if not user_id or not term_id or FOLLOWUP_CONTEXT_N <= 0:
        return False
    cur = _load_context_cursor().get(user_id)
    if not isinstance(cur, dict):
        return False
    if cur.get("term_id") != term_id:
        return False
    at = cur.get("at")
    return isinstance(at, (int, float)) and (now - at) <= FOLLOWUP_CONTEXT_TTL


def _mark_context_sent(user_ids, term_id: str, now: float) -> None:
    uids = [str(u) for u in (user_ids or ()) if u]
    if not uids or not term_id:
        return
    try:
        with _file_lock(CONTEXT_CURSOR_LOCK):
            data = {
                k: v for k, v in _load_context_cursor().items()
                if isinstance(v, dict) and isinstance(v.get("at"), (int, float))
                and v["at"] > now - 86400
            }
            for u in uids:
                data[u] = {"term_id": str(term_id), "at": int(now)}
            _atomic_write_json(CONTEXT_CURSOR, data)
    except Exception:
        pass


def digest(record: dict, redelivered: bool = False,
           context: bool = True, max_text: int = None,
           since_message_id: str = None,
           context_limit: int = None,
           context_max_chars: int = None) -> str:
    text = record.get("text") or ""
    line = {
        "key": record_key(record),
        "from_user_id": record.get("from_user_id"),
        "message_id": record.get("message_id"),
        "text": text if max_text is None else _clip(text, max_text),
    }
    if record.get("voice_transcript"):
        line["voice_transcript"] = record["voice_transcript"]
    if record.get("media"):
        line["media"] = [_public_media_view(m) for m in record["media"]]
    if record.get("reply_to_id"):
        line["reply_to_id"] = record["reply_to_id"]
    if record.get("reply_to_text"):
        line["reply_to_text"] = _clip(record["reply_to_text"], 500)
    if record.get("reply_to_media"):
        line["reply_to_media"] = [_public_media_view(m) for m in record["reply_to_media"]]
    if redelivered:
        line["redelivered"] = True
    if context:
        earlier = recent_context(
            record,
            limit=context_limit,
            max_chars=context_max_chars,
            since_message_id=since_message_id,
        )
        if earlier:
            line["context"] = earlier
    return json.dumps(line, ensure_ascii=False)


def format_batch(records: list, redelivered: bool = False,
                 term_id: str = None) -> list:
    """Format wake records without repeating older chat context in one batch.

    When ``term_id`` is provided for non-redelivered follow-up messages within
    the same watcher shift, trims the repeated context window to a compact
    recent anchor (``followup_context_messages`` / ``followup_context_max_chars``)
    so multi-turn chats do not re-inject 32 KB of duplicate history every turn.
    """
    now = time.time()
    lines = []
    last_mid_by_user = {}
    sent_users = set()
    for rec in records:
        uid = rec.get("from_user_id")
        since = last_mid_by_user.get(uid)
        ctx_limit = None
        ctx_max_chars = None
        if (
            not redelivered
            and since is None
            and term_id
            and _is_same_term_followup(uid, term_id, now)
        ):
            ctx_limit = FOLLOWUP_CONTEXT_N
            ctx_max_chars = FOLLOWUP_CONTEXT_MAX_CHARS
        lines.append(
            digest(
                rec,
                redelivered=redelivered,
                since_message_id=since,
                context_limit=ctx_limit,
                context_max_chars=ctx_max_chars,
            )
        )
        if uid:
            sent_users.add(uid)
            if rec.get("message_id"):
                last_mid_by_user[uid] = str(rec["message_id"])
    if term_id and sent_users:
        _mark_context_sent(sent_users, term_id, now)
    return lines


def classify_due(records: list, claims: dict = None) -> tuple:
    """Split due_pending() records into (fresh, redelivered) based on prior claims."""
    if claims is None:
        claims = load_claims()
    fresh = []
    redelivered = []
    for rec in records:
        key = record_key(rec)
        if key and key in claims:
            redelivered.append(rec)
        else:
            fresh.append(rec)
    return fresh, redelivered


# --- Ingestion pipeline (shared by fetch.py, poller.py & watch.py) -----

def ingest_response(resp: dict, current_buf: str,
                    current_timeout_ms: int = 35000) -> list:
    """Process one successful getupdates response and advance cursor safely."""
    os.makedirs(BASE, exist_ok=True)
    msgs = resp.get("msgs") or []
    already_seen = seen_message_keys()
    relevant = []

    if msgs:
        for raw_msg in msgs:
            if not isinstance(raw_msg, dict):
                continue
            record = compact(raw_msg)
            if is_dropped(record):
                if record.get("message_type") == wx.MSG_TYPE_USER:
                    try:
                        with open(DROPPED, "a", encoding="utf-8") as df:
                            df.write(json.dumps(record, ensure_ascii=False) + "\n")
                    except Exception:
                        pass
                continue
            key = record_key(record)
            if not key or key in already_seen:
                continue
            already_seen.add(key)

            if record.get("context_token"):
                save_context_token(record["from_user_id"], record["context_token"])

            record["wake"] = True
            record["pulled_at"] = int(time.time())
            signal_typing(record)
            signal_watchdog(record)
            download_record_media(record)
            _append_queue_line(record)
            relevant.append(record)

    new_buf = resp.get("get_updates_buf")
    next_buf = new_buf if (isinstance(new_buf, str) and new_buf != "") else current_buf
    next_timeout = resp.get("longpolling_timeout_ms") or current_timeout_ms
    if next_buf != current_buf or next_timeout != current_timeout_ms:
        save_state(next_buf, int(next_timeout))
    return relevant


def _emit_relevant(fresh: list, redelivered: list) -> int:
    total = len(fresh) + len(redelivered)
    if total == 0:
        print("NONE")
        return 0
    print("RELEVANT %d" % total)
    for line in format_batch(fresh):
        print(line)
    for line in format_batch(redelivered, redelivered=True):
        print(line)
    return 0


def main() -> int:
    os.makedirs(BASE, exist_ok=True)
    rem = session_pause_remaining()
    if rem > 0:
        print("STALE_TOKEN paused for %ds (errcode -14; re-scan QR login)" % rem)
        return 1

    # Never race getupdates against an active healthy background poller.
    healthy, reason, _ = poller_is_healthy()
    if healthy:
        claims = load_claims()
        due = due_pending()
        fresh, redelivered = classify_due(due, claims=claims)
        keys = [record_key(r) for r in due]
        claim(keys)
        record_dispatch(keys)
        return _emit_relevant(fresh, redelivered)
    if reason == "stale_token":
        print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
        return 1

    if is_lock_held(POLLER_LOCK):
        stop_poller(timeout_secs=2.0)

    # Try exclusive poller.lock for a single short catch-up poll.
    lock_fh = open(POLLER_LOCK, "a+")
    locked = False
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            locked = False

        if not locked:
            claims = load_claims()
            due = due_pending()
            fresh, redelivered = classify_due(due, claims=claims)
            keys = [record_key(r) for r in due]
            claim(keys)
            record_dispatch(keys)
            return _emit_relevant(fresh, redelivered)

        ns = maybe_notify_start(force=False)
        if ns.get("stale_token"):
            print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
            return 1
        st = load_state()
        resp = wx.get_updates(st["get_updates_buf"], timeout_ms=5000, base_url=BASE_URL)
        if wx.is_stale_token(resp):
            pause_session("stale_token (-14)")
            print("STALE_TOKEN errcode=-14; bot token expired, please re-scan QR login")
            return 1
        if not wx.is_api_ok(resp):
            print("ERROR " + str(resp.get("errmsg") or resp)[:200])
            return 1
        relevant = ingest_response(resp, st["get_updates_buf"], st["longpolling_timeout_ms"])
    finally:
        if locked:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except Exception:
                pass
        lock_fh.close()

    # Keep WeChat online after one-shot fetch (e.g. manual diagnostics) if poller.py is installed.
    if os.path.isfile(poller_script_path()):
        ensure_poller(handover=False, startup_wait=1.0)

    claims = load_claims()
    rel_keys = [record_key(r) for r in relevant]
    claim(rel_keys)
    due = due_pending()
    fresh_due, redelivered = classify_due(due, claims=claims)
    due_keys = [record_key(r) for r in due]
    claim(due_keys)
    record_dispatch(rel_keys + [k for k in due_keys if k not in rel_keys])
    return _emit_relevant(relevant + fresh_due, redelivered)


if __name__ == "__main__":
    sys.exit(main())
