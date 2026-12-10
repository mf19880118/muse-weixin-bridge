#!/usr/bin/env python3
"""Answer and close WeChat ClawBot messages; the only writer of handled.txt.

  inbox.py reply --key <key> --text "..."      reply (auto-attaching
                                               context_token) and close
  inbox.py reply --key <key> --text-file f     same, text read from file
  inbox.py reply --key <key> --text "..." --interim
                                               interim reply, keep open
  inbox.py send-media --key <key> --file <p> [--kind auto|image|file|video]
                      [--caption "..."] [--close] [--interim]
                                               send image/file/video with
                                               the message's context_token
  inbox.py close --key <key> [--sent-id <id>] [--via file] [--text "..."]
                                               close after an external
                                               media send; logs latency
                                               and records chat history
  inbox.py skip --key <key> --reason "..."     refused for owner DM msgs
  inbox.py list                                show open messages
  inbox.py history [--to <user_id>] [--limit 80] [--max-chars 65536]
                                               read deep 2-way history
  inbox.py stats [--last 20]                   reply latency stats
"""
import argparse
import json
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

SKIPPED = os.path.join(BASE, "skipped.log")
CLOSED = os.path.join(BASE, "closed.log")
LATENCY = os.path.join(BASE, "latency.log")
CHUNK = 2000  # Comfortable WeChat mobile bubble chunk size


def parse_key(key: str):
    uid, sep, mid = (key or "").rpartition(":")
    if not sep or not uid or not mid:
        raise ValueError("bad key")
    return uid, mid


def _resolve_context_token(user_id: str, record: dict):
    """Return (context_token, stale_warning_or_empty)."""
    tok = (record.get("context_token") or "").strip()
    info = F.get_context_token_info(user_id)
    if not tok:
        tok = str(info.get("token") or "").strip()
    warn = ""
    updated = record.get("date") or info.get("updated_at")
    if isinstance(updated, (int, float)) and (time.time() - updated) > F.REPLY_WINDOW_SECS:
        warn = "warning: last user message > 24h ago (WeChat ClawBot 24h reply window may reject)"
    return tok, warn


def log_latency(key: str, record: dict, interim: bool) -> None:
    try:
        now = time.time()
        sent = record.get("date")
        pulled = record.get("pulled_at")
        entry = {
            "key": key,
            "at": int(now),
            "interim": bool(interim),
            "from": record.get("from_user_id"),
        }
        if isinstance(sent, (int, float)):
            entry["total_secs"] = max(0, int(now - sent))
            if isinstance(pulled, (int, float)):
                entry["wait_secs"] = max(0, int(pulled - sent))
        if isinstance(pulled, (int, float)):
            entry["handle_secs"] = max(0, int(now - pulled))
        os.makedirs(BASE, exist_ok=True)
        with open(LATENCY, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else None


def cmd_stats(last: int) -> int:
    first = {}
    try:
        with open(LATENCY, "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if isinstance(entry, dict) and entry.get("key"):
                    first.setdefault(entry["key"], entry)
    except Exception:
        pass
    rows = list(first.values())[-last:]
    print("STATS %d" % len(rows))
    if not rows:
        return 0
    parts = []
    for name, label in (
        ("total_secs", "sent->first reply"),
        ("wait_secs", "sent->pulled"),
        ("handle_secs", "pulled->first reply"),
    ):
        mid = _median([r[name] for r in rows if name in r])
        if mid is not None:
            parts.append("%s %ds" % (label, mid))
    print("MEDIAN " + " | ".join(parts))
    for row in rows[-10:]:
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_list() -> int:
    now = time.time()
    claims = F.load_claims()
    pending = F.pending_records(now)
    print("OPEN %d" % len(pending))
    for rec in pending:
        line = json.loads(F.digest(rec, context=False, max_text=300))
        expires = claims.get(line["key"])
        left = int(expires - now) if isinstance(expires, (int, float)) else 0
        line["claimed_for_secs"] = max(0, left)
        print(json.dumps(line, ensure_ascii=False))
    return 0


def cmd_history(user_id: str, limit: int, item_chars: int,
                max_chars: int) -> int:
    target = (user_id or "").strip()
    if not target and F.OWNER_IDS:
        target = sorted(F.OWNER_IDS)[0]
    rows = F.chat_history(
        target, limit=limit, item_chars=item_chars, max_chars=max_chars)
    print("HISTORY %d" % len(rows))
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_reply(key: str, text: str, interim: bool,
              filter_md: bool = True) -> int:
    try:
        user_id, message_id = parse_key(key)
    except ValueError:
        print("ERROR bad key, expected user_id:message_id")
        return 2
    text = (text or "").strip()
    if not text:
        print("ERROR empty text")
        return 2
    record = F.find_record(key) or {}
    context_token, warn = _resolve_context_token(user_id, record)
    if not context_token:
        print("ERROR missing context_token for %s; cannot send WeChat reply" % user_id)
        return 1

    body = F.wx.filter_markdown(text) if filter_md else text
    chunks = [body[i:i + CHUNK] for i in range(0, len(body), CHUNK)]
    sent_ids = []
    for chunk in chunks:
        try:
            res = F.wx.send_text(
                user_id,
                chunk,
                context_token=context_token,
                base_url=F.BASE_URL,
                filter_md=False,  # already filtered above
            )
        except Exception as exc:
            res = {"ok": False, "description": str(exc)}
        if not res.get("ok"):
            suffix = (" (%s)" % warn) if warn else ""
            print("ERROR send failed, message stays open: %s%s"
                  % (str(res.get("description") or res)[:200], suffix))
            return 1
        sent_ids.append(res.get("message_id"))

    log_latency(key, record, interim)
    F.record_bot_reply(user_id, message_id, body, sent_ids=sent_ids, interim=interim)
    if interim:
        F.claim([key], ttl=F.WORKING_TTL)
        print("SENT interim %s (still open) %s" % (key, json.dumps(sent_ids)))
    else:
        F.mark_handled(key)
        print("DONE %s %s" % (key, json.dumps(sent_ids)))
    return 0


def cmd_send_media(key: str, file_path: str, kind: str = "auto",
                   caption: str = "", close: bool = False,
                   interim: bool = False) -> int:
    try:
        user_id, message_id = parse_key(key)
    except ValueError:
        print("ERROR bad key, expected user_id:message_id")
        return 2
    record = F.find_record(key) or {}
    context_token, warn = _resolve_context_token(user_id, record)
    if not context_token:
        print("ERROR missing context_token for %s; cannot send WeChat media" % user_id)
        return 1
    try:
        res = F.wx.upload_and_send_media(
            user_id,
            file_path,
            media_kind=kind,
            caption=caption,
            context_token=context_token,
            base_url=F.BASE_URL,
            cdn_base_url=F.CDN_BASE_URL,
        )
    except Exception as exc:
        res = {"ok": False, "description": str(exc)}
    if not res.get("ok"):
        suffix = (" (%s)" % warn) if warn else ""
        print("ERROR send-media failed: %s%s"
              % (str(res.get("description") or res)[:200], suffix))
        return 1

    sent_id = res.get("message_id")
    fname = os.path.basename(file_path)
    summary = (caption.strip() + " " if (caption or "").strip() else "") + "[发送附件: %s]" % fname
    if close or interim:
        return cmd_close(
            key, sent_id=sent_id, via=kind, text=summary, interim=interim
        )
    F.record_bot_reply(user_id, message_id, summary, sent_ids=[sent_id], interim=True)
    print("SENT_MEDIA %s %s" % (key, json.dumps([sent_id])))
    return 0


def cmd_close(key: str, sent_id: str = None, via: str = "",
              text: str = "", interim: bool = False) -> int:
    try:
        user_id, message_id = parse_key(key)
    except ValueError:
        print("ERROR bad key, expected user_id:message_id")
        return 2
    record = F.find_record(key) or {}
    log_latency(key, record, interim)
    summary = (text or "").strip()
    if not summary:
        summary = "[%s]" % via.strip() if (via or "").strip() else "[已回复]"
    sent_ids = [sent_id] if sent_id else None
    F.record_bot_reply(user_id, message_id, summary, sent_ids=sent_ids, interim=interim)
    if interim:
        F.claim([key], ttl=F.WORKING_TTL)
        print("CLOSED interim %s (still open)" % key)
        return 0
    F.mark_handled(key)
    try:
        os.makedirs(BASE, exist_ok=True)
        with open(CLOSED, "a", encoding="utf-8") as fh:
            fh.write("%s %s via=%s sent_id=%s %s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S %Z"), key,
                via or "-", sent_id or "-", summary[:160]))
    except Exception:
        pass
    if sent_id:
        print("CLOSED %s [%s]" % (key, sent_id))
    else:
        print("CLOSED %s" % key)
    return 0


def cmd_skip(key: str, reason: str) -> int:
    try:
        parse_key(key)
    except ValueError:
        print("ERROR bad key, expected user_id:message_id")
        return 2
    record = F.find_record(key)
    if record and record.get("wake"):
        print("REFUSED %s is a direct message from the owner: "
              "answer it with `inbox.py reply` or `inbox.py send-media --close`" % key)
        return 2
    F.mark_handled(key)
    try:
        os.makedirs(BASE, exist_ok=True)
        with open(SKIPPED, "a", encoding="utf-8") as fh:
            fh.write("%s %s %s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S %Z"), key, reason or ""))
    except Exception:
        pass
    print("SKIPPED %s" % key)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="WeChat ClawBot inbox")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")

    p_hist = sub.add_parser("history")
    p_hist.add_argument("--to", default="")
    p_hist.add_argument("--limit", type=int, default=80)
    p_hist.add_argument("--max-chars", type=int, default=65536)
    p_hist.add_argument("--item-chars", type=int, default=2000)

    p_stats = sub.add_parser("stats")
    p_stats.add_argument("--last", type=int, default=20)

    p_reply = sub.add_parser("reply")
    p_reply.add_argument("--key", required=True)
    grp = p_reply.add_mutually_exclusive_group(required=True)
    grp.add_argument("--text")
    grp.add_argument("--text-file")
    p_reply.add_argument("--interim", action="store_true")
    p_reply.add_argument("--no-filter-md", action="store_true")

    p_media = sub.add_parser("send-media")
    p_media.add_argument("--key", required=True)
    p_media.add_argument("--file", required=True)
    p_media.add_argument("--kind", default="auto",
                         choices=["auto", "image", "file", "video"])
    p_media.add_argument("--caption", default="")
    p_media.add_argument("--close", action="store_true")
    p_media.add_argument("--interim", action="store_true")

    p_close = sub.add_parser("close")
    p_close.add_argument("--key", required=True)
    p_close.add_argument("--sent-id", default=None)
    p_close.add_argument("--via", default="")
    p_close.add_argument("--text", "--note", "--summary", "--reason",
                         dest="text", default="")
    p_close.add_argument("--interim", action="store_true")

    p_skip = sub.add_parser("skip")
    p_skip.add_argument("--key", required=True)
    p_skip.add_argument("--reason", default="")

    args = parser.parse_args()
    if args.cmd == "list":
        return cmd_list()
    if args.cmd == "history":
        return cmd_history(args.to, args.limit, args.item_chars, args.max_chars)
    if args.cmd == "stats":
        return cmd_stats(args.last)
    if args.cmd == "reply":
        text = args.text
        if args.text_file:
            with open(args.text_file, "r", encoding="utf-8") as fh:
                text = fh.read()
        return cmd_reply(args.key, text, args.interim,
                         filter_md=not args.no_filter_md)
    if args.cmd == "send-media":
        return cmd_send_media(
            args.key, args.file, kind=args.kind, caption=args.caption,
            close=args.close, interim=args.interim,
        )
    if args.cmd == "close":
        return cmd_close(
            args.key, sent_id=args.sent_id, via=args.via,
            text=args.text, interim=args.interim,
        )
    return cmd_skip(args.key, args.reason)


if __name__ == "__main__":
    sys.exit(main())
