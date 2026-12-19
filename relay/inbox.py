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
TURNS_LOG = os.path.join(BASE, "turns.log")
CHUNK = 2000  # Comfortable WeChat mobile bubble chunk size
try:
    SLOW_TURN_SECS = int(getattr(F, "_CONFIG", {}).get("slow_turn_secs", 180) or 180)
except (TypeError, ValueError):
    SLOW_TURN_SECS = 180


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


def _infer_msg_type(record: dict) -> str:
    media = record.get("media") if isinstance(record, dict) else None
    if isinstance(media, list) and media:
        first = media[0]
        if isinstance(first, dict) and first.get("kind"):
            return str(first["kind"])
    return "text"


def _parse_stages(items) -> dict:
    stages = {}
    for raw in items or ():
        if not isinstance(raw, str) or "=" not in raw:
            continue
        k, _, v = raw.partition("=")
        k = k.strip()
        v = v.strip().rstrip("sS")
        if not k:
            continue
        try:
            stages[k] = round(float(v), 2)
        except ValueError:
            continue
    return stages


def _format_turn_line(entry: dict, slow_secs: int) -> str:
    ts = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(entry.get("at", time.time())))
    kind = "INTERIM" if entry.get("interim") else "FINAL"
    total = entry.get("total_secs")
    total_str = ("%ds" % total) if isinstance(total, (int, float)) else "?s"
    flag = " [SLOW>%ds]" % slow_secs if entry.get("over_budget") else ""
    segs = []
    if isinstance(entry.get("wait_secs"), (int, float)):
        segs.append("pull=%ds" % entry["wait_secs"])
    if isinstance(entry.get("queue_wait_secs"), (int, float)):
        segs.append("queue=%ds" % entry["queue_wait_secs"])
    if isinstance(entry.get("agent_secs"), (int, float)):
        segs.append("agent=%ds" % entry["agent_secs"])
    elif isinstance(entry.get("handle_secs"), (int, float)):
        segs.append("handle=%ds" % entry["handle_secs"])
    meta = []
    if entry.get("via"):
        meta.append("via=%s" % entry["via"])
    if entry.get("msg_type"):
        meta.append("type=%s" % entry["msg_type"])
    if isinstance(entry.get("dispatch_count"), int):
        meta.append("dispatches=%d" % entry["dispatch_count"])
    parts = [ts, "%s %s%s" % (kind, total_str, flag)]
    if segs:
        parts.append(" ".join(segs))
    if meta:
        parts.append(" ".join(meta))
    parts.append("key=%s" % entry.get("key", ""))
    stages = entry.get("stages")
    if isinstance(stages, dict) and stages:
        parts.append("stages=" + ",".join("%s:%ss" % (k, v) for k, v in stages.items()))
    if entry.get("note"):
        parts.append("note=%s" % str(entry["note"])[:120])
    return " | ".join(parts)


def log_latency(key: str, record: dict, interim: bool,
                via: str = "", stages: dict = None,
                note: str = "", slow_secs: int = None) -> None:
    try:
        now = time.time()
        budget = SLOW_TURN_SECS if slow_secs is None else int(slow_secs)
        sent = record.get("date")
        pulled = record.get("pulled_at")
        dinfo = F.get_dispatch_info(key) if hasattr(F, "get_dispatch_info") else {}
        first_disp = dinfo.get("first_at")
        last_disp = dinfo.get("last_at")
        entry = {
            "key": key,
            "at": int(now),
            "interim": bool(interim),
            "from": record.get("from_user_id"),
            "msg_type": _infer_msg_type(record),
        }
        if via:
            entry["via"] = str(via)
        if isinstance(sent, (int, float)):
            entry["sent_at"] = int(sent)
            entry["total_secs"] = max(0, int(now - sent))
            if isinstance(pulled, (int, float)):
                entry["wait_secs"] = max(0, int(pulled - sent))
        if isinstance(pulled, (int, float)):
            entry["pulled_at"] = int(pulled)
            entry["handle_secs"] = max(0, int(now - pulled))
        if isinstance(first_disp, (int, float)):
            entry["first_dispatched_at"] = int(first_disp)
            entry["dispatched_at"] = int(last_disp if isinstance(last_disp, (int, float)) else first_disp)
            entry["dispatch_count"] = int(dinfo.get("count") or 1)
            if isinstance(pulled, (int, float)):
                entry["queue_wait_secs"] = max(0, int(first_disp - pulled))
            entry["agent_secs"] = max(0, int(now - first_disp))
            if dinfo.get("term_id"):
                entry["term_id"] = str(dinfo["term_id"])
        if isinstance(entry.get("total_secs"), (int, float)):
            entry["over_budget"] = bool(entry["total_secs"] > budget)
        if isinstance(stages, dict) and stages:
            entry["stages"] = stages
        if note and str(note).strip():
            entry["note"] = str(note).strip()[:160]
        os.makedirs(BASE, exist_ok=True)
        with open(LATENCY, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        with open(TURNS_LOG, "a", encoding="utf-8") as fh:
            fh.write(_format_turn_line(entry, budget) + "\n")
    except Exception:
        pass


def _percentile(values, pct: float):
    values = sorted(values)
    if not values:
        return None
    if pct <= 0:
        return values[0]
    if pct >= 100:
        return values[-1]
    idx = min(len(values) - 1, int(round((pct / 100.0) * (len(values) - 1))))
    return values[idx]


def _median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else None


def _summarize_turns(slow_secs: int) -> list:
    turns = {}
    order = []
    try:
        with open(LATENCY, "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if not isinstance(entry, dict) or not entry.get("key"):
                    continue
                key = entry["key"]
                t = turns.get(key)
                if t is None:
                    t = {
                        "key": key,
                        "first": entry,
                        "final": None,
                        "last": entry,
                        "interim_count": 0,
                        "reply_count": 0,
                        "stages": {},
                    }
                    turns[key] = t
                    order.append(key)
                t["reply_count"] += 1
                t["last"] = entry
                if entry.get("interim"):
                    t["interim_count"] += 1
                else:
                    t["final"] = entry
                if isinstance(entry.get("stages"), dict):
                    t["stages"].update(entry["stages"])
    except Exception:
        pass

    rows = []
    for key in order:
        t = turns[key]
        first = t["first"]
        final = t["final"] or t["last"]
        final_total = final.get("total_secs")
        row = {
            "key": key,
            "at": final.get("at"),
            "from": final.get("from") or first.get("from"),
            "closed": t["final"] is not None,
            "interim_count": t["interim_count"],
            "reply_count": t["reply_count"],
            "first_total_secs": first.get("total_secs"),
            "final_total_secs": final_total,
            "total_secs": first.get("total_secs"),
            "wait_secs": final.get("wait_secs", first.get("wait_secs")),
            "handle_secs": first.get("handle_secs"),
            "final_handle_secs": final.get("handle_secs"),
            "over_budget": bool(isinstance(final_total, (int, float)) and final_total > slow_secs),
        }
        for opt in ("queue_wait_secs", "agent_secs", "dispatch_count", "via", "msg_type", "note"):
            val = final.get(opt)
            if val is None:
                val = first.get(opt)
            if val is not None:
                row[opt] = val
        if t["stages"]:
            row["stages"] = t["stages"]
        rows.append(row)
    return rows


def cmd_stats(last: int = 20, slow_secs: int = None, slow_only: bool = False) -> int:
    budget = SLOW_TURN_SECS if slow_secs is None else int(slow_secs)
    rows = _summarize_turns(budget)[-last:]
    print("STATS %d" % len(rows))
    if not rows:
        return 0
    parts = []
    for name, label in (
        ("total_secs", "sent->first reply"),
        ("wait_secs", "sent->pulled"),
        ("handle_secs", "pulled->first reply"),
    ):
        mid = _median([r[name] for r in rows if isinstance(r.get(name), (int, float))])
        if mid is not None:
            parts.append("%s %ds" % (label, mid))
    print("MEDIAN " + " | ".join(parts))

    final_totals = [r["final_total_secs"] for r in rows if isinstance(r.get("final_total_secs"), (int, float))]
    slow_rows = [r for r in rows if r.get("over_budget")]
    if final_totals:
        print(
            "FINAL p50=%ds | p90=%ds | max=%ds | over_%ds=%d/%d"
            % (
                _median(final_totals),
                _percentile(final_totals, 90),
                max(final_totals),
                budget,
                len(slow_rows),
                len(rows),
            )
        )
    stage_parts = []
    for name, label in (
        ("wait_secs", "pull"),
        ("queue_wait_secs", "queue"),
        ("agent_secs", "agent"),
    ):
        vals = [r[name] for r in rows if isinstance(r.get(name), (int, float))]
        if vals:
            stage_parts.append("%s=%ds" % (label, _median(vals)))
    if stage_parts:
        print("STAGES(final p50) " + " | ".join(stage_parts))

    if slow_rows:
        print("SLOW (>%ds) %d" % (budget, len(slow_rows)))
        for r in slow_rows:
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["at"])) if r.get("at") else "-"
            bits = ["%s" % ts, "final=%ds" % r["final_total_secs"]]
            if isinstance(r.get("first_total_secs"), (int, float)) and r["first_total_secs"] != r["final_total_secs"]:
                bits.append("first=%ds" % r["first_total_secs"])
            if isinstance(r.get("wait_secs"), (int, float)):
                bits.append("pull=%ds" % r["wait_secs"])
            if isinstance(r.get("queue_wait_secs"), (int, float)):
                bits.append("queue=%ds" % r["queue_wait_secs"])
            if isinstance(r.get("agent_secs"), (int, float)):
                bits.append("agent=%ds" % r["agent_secs"])
            elif isinstance(r.get("final_handle_secs"), (int, float)):
                bits.append("handle=%ds" % r["final_handle_secs"])
            if r.get("via"):
                bits.append("via=%s" % r["via"])
            if r.get("stages"):
                bits.append("stages=" + ",".join("%s:%ss" % (k, v) for k, v in r["stages"].items()))
            bits.append("key=%s" % r["key"])
            print("  " + " | ".join(bits))

    display = slow_rows if slow_only else rows[-10:]
    for row in display:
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
              filter_md: bool = True, stages: dict = None,
              latency_note: str = "") -> int:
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

    log_latency(key, record, interim, via="text", stages=stages, note=latency_note)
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
                   interim: bool = False, stages: dict = None,
                   latency_note: str = "") -> int:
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
            key, sent_id=sent_id, via=kind, text=summary, interim=interim,
            stages=stages, latency_note=latency_note or fname,
        )
    log_latency(key, record, True, via=kind, stages=stages, note=latency_note or fname)
    F.record_bot_reply(user_id, message_id, summary, sent_ids=[sent_id], interim=True)
    print("SENT_MEDIA %s %s" % (key, json.dumps([sent_id])))
    return 0


def cmd_close(key: str, sent_id: str = None, via: str = "",
              text: str = "", interim: bool = False,
              stages: dict = None, latency_note: str = "") -> int:
    try:
        user_id, message_id = parse_key(key)
    except ValueError:
        print("ERROR bad key, expected user_id:message_id")
        return 2
    record = F.find_record(key) or {}
    log_latency(key, record, interim, via=via or "close", stages=stages, note=latency_note)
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
    p_stats.add_argument("--slow-secs", type=int, default=SLOW_TURN_SECS)
    p_stats.add_argument("--slow-only", action="store_true")

    p_reply = sub.add_parser("reply")
    p_reply.add_argument("--key", required=True)
    grp = p_reply.add_mutually_exclusive_group(required=True)
    grp.add_argument("--text")
    grp.add_argument("--text-file")
    p_reply.add_argument("--interim", action="store_true")
    p_reply.add_argument("--no-filter-md", action="store_true")
    p_reply.add_argument("--stage", action="append", default=[],
                         help="Optional stage timing key=secs (repeatable)")
    p_reply.add_argument("--latency-note", default="")

    p_media = sub.add_parser("send-media")
    p_media.add_argument("--key", required=True)
    p_media.add_argument("--file", required=True)
    p_media.add_argument("--kind", default="auto",
                         choices=["auto", "image", "file", "video"])
    p_media.add_argument("--caption", default="")
    p_media.add_argument("--close", action="store_true")
    p_media.add_argument("--interim", action="store_true")
    p_media.add_argument("--stage", action="append", default=[])
    p_media.add_argument("--latency-note", default="")

    p_close = sub.add_parser("close")
    p_close.add_argument("--key", required=True)
    p_close.add_argument("--sent-id", default=None)
    p_close.add_argument("--via", default="")
    p_close.add_argument("--text", "--note", "--summary", "--reason",
                         dest="text", default="")
    p_close.add_argument("--interim", action="store_true")
    p_close.add_argument("--stage", action="append", default=[])
    p_close.add_argument("--latency-note", default="")

    p_skip = sub.add_parser("skip")
    p_skip.add_argument("--key", required=True)
    p_skip.add_argument("--reason", default="")

    args = parser.parse_args()
    if args.cmd == "list":
        return cmd_list()
    if args.cmd == "history":
        return cmd_history(args.to, args.limit, args.item_chars, args.max_chars)
    if args.cmd == "stats":
        return cmd_stats(args.last, slow_secs=args.slow_secs, slow_only=args.slow_only)
    if args.cmd == "reply":
        text = args.text
        if args.text_file:
            with open(args.text_file, "r", encoding="utf-8") as fh:
                text = fh.read()
        return cmd_reply(args.key, text, args.interim,
                         filter_md=not args.no_filter_md,
                         stages=_parse_stages(args.stage),
                         latency_note=args.latency_note)
    if args.cmd == "send-media":
        return cmd_send_media(
            args.key, args.file, kind=args.kind, caption=args.caption,
            close=args.close, interim=args.interim,
            stages=_parse_stages(args.stage),
            latency_note=args.latency_note,
        )
    if args.cmd == "close":
        return cmd_close(
            args.key, sent_id=args.sent_id, via=args.via,
            text=args.text, interim=args.interim,
            stages=_parse_stages(args.stage),
            latency_note=args.latency_note,
        )
    return cmd_skip(args.key, args.reason)


if __name__ == "__main__":
    sys.exit(main())
