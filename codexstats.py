#!/usr/bin/env python3
"""Summarize token and activity metrics from local Codex JSONL session logs."""
import argparse
import datetime as dt
import json
import os
import shutil
import sys
import time
from pathlib import Path


def read_session(path):
    meta, turns, quota, tools, compacted, completed = {}, {}, [], {}, 0, set()
    compacted_turns, last_activity = set(), None
    live_total_usage, model_context_window = None, None
    current_turn_id = None
    try:
        stream = path.open(encoding="utf-8")
    except OSError:
        return None
    with stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                continue
            kind, p = row.get("type"), row.get("payload") or {}
            if row.get("timestamp"):
                last_activity = row["timestamp"]
            if kind == "session_meta":
                meta.update(p)
            elif kind == "token_usage_record":
                usage = p.get("turn_token_usage") or p.get("usage") or {}
                tid = p.get("turn_id") or "unknown"
                current_turn_id = tid
                t = turns.setdefault(tid, {"turn_id": tid, "usage": {}, "timestamp": row.get("timestamp")})
                t["usage"].update({k: v for k, v in usage.items() if isinstance(v, (int, float))})
                response_usage = p.get("usage") or {}
                if isinstance(response_usage.get("input_tokens"), (int, float)):
                    t["context_tokens"] = response_usage["input_tokens"]
            elif kind == "event_msg":
                event_type = p.get("type")
                tid = p.get("turn_id")
                if event_type == "task_started" and tid:
                    current_turn_id = tid
                    t = turns.setdefault(tid, {"turn_id": tid, "usage": {}, "timestamp": row.get("timestamp")})
                    t["started_at"] = p.get("started_at")
                if event_type == "task_complete" and tid:
                    t = turns.setdefault(tid, {"turn_id": tid, "usage": {}, "timestamp": row.get("timestamp")})
                    duration_ms = p.get("duration_ms")
                    if isinstance(duration_ms, (int, float)):
                        t["runtime_seconds"] = duration_ms / 1000
                    completed.add(p["turn_id"])
                if event_type in ("turn_complete", "turn_completed") and tid:
                    completed.add(tid)
                if p.get("type") == "token_count" and p.get("rate_limits") is not None:
                    limits = p.get("rate_limits")
                    if not quota or limits != quota[-1].get("limits"):
                        quota.append({"timestamp": row.get("timestamp"), "limits": limits})
                if p.get("type") == "token_count":
                    info = p.get("info") or {}
                    if isinstance(info.get("total_token_usage"), dict):
                        live_total_usage = info["total_token_usage"]
                    if isinstance(info.get("model_context_window"), (int, float)):
                        model_context_window = info["model_context_window"]
                    last_usage = info.get("last_token_usage") or {}
                    if current_turn_id and isinstance(last_usage.get("input_tokens"), (int, float)):
                        t = turns.setdefault(current_turn_id, {"turn_id": current_turn_id, "usage": {}, "timestamp": row.get("timestamp")})
                        t["context_tokens"] = last_usage["input_tokens"]
                        if isinstance(info.get("model_context_window"), (int, float)):
                            t["context_window"] = info["model_context_window"]
                if p.get("type") == "collab_agent_spawn_end":
                    tools["subagent_spawns"] = tools.get("subagent_spawns", 0) + 1
            elif kind == "response_item":
                typ = p.get("type")
                if typ in ("function_call", "custom_tool_call"):
                    name = p.get("name") or "unknown"
                    tools[name] = tools.get(name, 0) + 1
                    if "agent" in name.lower() or "spawn" in name.lower():
                        tools["subagent_calls"] = tools.get("subagent_calls", 0) + 1
            elif kind in ("compacted", "compaction"):
                compacted += 1
                latest = p.get("latest_token_usage_record") or {}
                if latest.get("turn_id"):
                    compacted_turns.add(latest["turn_id"])
    if not meta and not turns and not quota and not tools:
        return None
    ordered = sorted(turns.values(), key=lambda x: (x.get("timestamp") or "", x["turn_id"]))
    previous = None
    for turn in ordered:
        n = turn.get("context_tokens")
        turn["context_growth"] = n - previous if n is not None and previous is not None else None
        turn["compacted"] = turn["turn_id"] in compacted_turns
        started_at = turn.get("started_at")
        if turn.get("runtime_seconds") is None and isinstance(started_at, (int, float)) and turn["turn_id"] not in completed:
            turn["runtime_seconds"] = max(0, time.time() - started_at)
        if n is not None:
            previous = n
    unfinished = bool(ordered and ordered[-1]["turn_id"] not in completed)
    runtime = cumulative_turn_runtime(ordered)
    return {"session_id": meta.get("session_id") or meta.get("id") or path.stem,
            "log_id": meta.get("id") or path.stem,
            "file": str(path), "project": meta.get("cwd"), "started": meta.get("timestamp"),
            "last_activity": last_activity,
            "active": unfinished, "runtime_seconds": runtime, "turns": ordered, "quota_changes": quota,
            "tools": tools, "compaction_events": compacted, "live_total_usage": live_total_usage,
            "model_context_window": model_context_window,
            "subagent": bool(meta.get("source") and isinstance(meta.get("source"), dict) and "subagent" in meta["source"])}


def totals(turns):
    keys = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
    total = {k: sum(t["usage"].get(k, 0) for t in turns) for k in keys}
    total["uncached_input_tokens"] = max(0, total["input_tokens"] - total["cached_input_tokens"])
    total["total_tokens"] = sum(t["usage"].get("total_tokens", 0) for t in turns)
    return total


def cumulative_turn_runtime(turns):
    values = [turn.get("runtime_seconds") for turn in turns]
    if not values or any(not isinstance(value, (int, float)) for value in values):
        return None
    return sum(values)


def display_totals(session):
    result = totals(session["turns"])
    snapshot = session.get("live_total_usage")
    if isinstance(snapshot, dict):
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens"):
            if isinstance(snapshot.get(key), (int, float)):
                result[key] = snapshot[key]
        result["uncached_input_tokens"] = max(0, result["input_tokens"] - result["cached_input_tokens"])
    return result


def date_of(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except (ValueError, AttributeError):
        return None


def duration_text(seconds):
    if not isinstance(seconds, (int, float)):
        return "—"
    seconds = int(max(0, seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h {minutes:02}m" if hours else f"{minutes}m {seconds:02}s"


def format_quota(limits):
    if not isinstance(limits, dict):
        return [f"Snapshot: {limits}"]
    lines = []
    label = limits.get("limit_name") or limits.get("limit_id")
    if label or limits.get("plan_type"):
        lines.append(" · ".join(str(x) for x in (label, limits.get("plan_type")) if x))
    for key in ("primary", "secondary"):
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        minutes = window.get("window_minutes")
        period = f"{minutes // 60}h" if isinstance(minutes, (int, float)) and minutes % 60 == 0 and minutes < 1440 else (f"{minutes // 1440}d" if isinstance(minutes, (int, float)) and minutes % 1440 == 0 else f"{minutes}m" if minutes is not None else key)
        used = window.get("used_percent")
        text = f"{period}: {used:g}% used" if isinstance(used, (int, float)) else period
        reset = window.get("resets_at")
        if isinstance(reset, (int, float)):
            text += " · resets " + dt.datetime.fromtimestamp(reset).astimezone().strftime("%b %d %I:%M %p")
        lines.append(text)
    credits = limits.get("credits")
    if isinstance(credits, dict):
        if credits.get("unlimited"):
            lines.append("Credits: unlimited")
        elif credits.get("has_credits"):
            lines.append(f"Credits: {credits.get('balance', 'available')}")
        else:
            lines.append("Credits: none")
    if not lines:
        lines = [f"{key}: {value}" for key, value in limits.items() if value is not None]
    return lines


def scan_sessions(args, cache, force=False, force_paths=()):
    sessions = []
    if not args.logs.exists():
        return sessions
    for path in sorted(args.logs.rglob("*.jsonl")):
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            continue
        key = str(path)
        cached = cache.get(key)
        if force or key in force_paths or cached is None or cached[0] != mtime:
            session = read_session(path)
            cache[key] = (mtime, session)
        else:
            session = cached[1]
        if not session:
            continue
        if session["active"] and session["turns"]:
            active_turn = session["turns"][-1]
            started_at = active_turn.get("started_at")
            if isinstance(started_at, (int, float)):
                active_turn["runtime_seconds"] = max(0, time.time() - started_at)
        session["runtime_seconds"] = cumulative_turn_runtime(session["turns"])
        if args.session and args.session.lower() not in (session["session_id"] + " " + path.name).lower():
            continue
        if args.project and args.project.casefold() not in str(session["project"] or "").casefold():
            continue
        day = date_of(session.get("started")) or date_of(path.name[8:18])
        if args.since and (not day or day < dt.date.fromisoformat(args.since)):
            continue
        if args.until and (not day or day > dt.date.fromisoformat(args.until)):
            continue
        sessions.append(session)
    return sessions


def read_key(timeout):
    """Read one key event from the terminal, translating common arrow sequences."""
    if os.name == "nt":
        import msvcrt
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    code = msvcrt.getwch()
                    return {"H": "up", "P": "down", "K": "left", "M": "right",
                            "G": "home", "O": "end", "I": "pageup", "Q": "pagedown"}.get(code)
                return {"\r": "enter", " ": "space", "\x08": "backspace", "\x1b": "escape"}.get(ch, ch.lower())
            time.sleep(0.03)
        return None
    import select
    fd = sys.stdin.fileno()
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    ch = os.read(fd, 1).decode(errors="ignore")
    if ch != "\x1b":
        return {"\n": "enter", "\r": "enter", " ": "space", "\x08": "backspace", "\x7f": "backspace"}.get(ch, ch.lower())
    seq = ""
    for _ in range(5):
        ready, _, _ = select.select([fd], [], [], 0.03)
        if not ready:
            break
        seq += os.read(fd, 1).decode(errors="ignore")
        if seq[-1:] in "~ABCDHF":
            break
    return {"[A": "up", "[B": "down", "[D": "left", "[C": "right",
            "[H": "home", "[1~": "home", "[7~": "home",
            "[F": "end", "[4~": "end", "[8~": "end",
            "[5~": "pageup", "[6~": "pagedown"}.get(seq, "escape")


def fit(text, width):
    text = str(text).replace("\n", " ")
    return text if len(text) <= width else text[:max(0, width - 1)] + "…"


def local_time(value):
    try:
        stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone()
        return stamp.strftime("%Y-%m-%d %I:%M:%S %p")
    except (ValueError, AttributeError):
        return "time unavailable"


def local_time_short(value):
    try:
        stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone()
        return stamp.strftime("%Y-%m-%d %I:%M %p")
    except (ValueError, AttributeError):
        return "time unavailable"


def local_epoch(value):
    if not isinstance(value, (int, float)):
        return "—"
    try:
        return dt.datetime.fromtimestamp(value).astimezone().strftime("%I:%M:%S %p")
    except (ValueError, OSError, OverflowError):
        return "—"


def detail_page_size(session, height):
    quota_lines = format_quota(session["quota_changes"][-1]["limits"]) if session["quota_changes"] else []
    fixed = 19 + bool(session["tools"]) + (1 + len(quota_lines) if quota_lines else 0)
    rows = max(1, height - fixed)
    if len(session["turns"]) > rows:
        fixed += 1  # visible-row range indicator
    return max(1, height - fixed)


def dashboard(sessions, project_index, session_index, focus, paused, width, height, detail=False, turn_offset=0):
    projects = ["All projects"] + sorted({s["project"] for s in sessions if s.get("project")})
    project = None if project_index == 0 else projects[project_index]
    visible = [s for s in sessions if project is None or s.get("project") == project]
    session_index = min(session_index, max(0, len(visible) - 1))
    selected = visible[session_index] if visible else None
    left_width = max(26, min(40, width // 3))
    right_width = width - left_width - 3
    if detail and selected:
        u = display_totals(selected)
        live_state = "PAUSED" if paused else "LIVE MONITORING"
        live_color = "33" if paused else "32"
        session_state = "ACTIVE" if selected["active"] else "IDLE"
        state_color = "32" if selected["active"] else "90"
        lines = ["\033[H\033[2J", f"\033[1;97m  SESSION DETAIL  \033[0m  \033[1m{selected['session_id']}\033[0m  |  \033[1;{state_color}m{session_state}\033[0m  |  \033[1;{live_color}m{live_state}\033[0m"]
        lines.append(f" \033[36mPROJECT\033[0m  {selected.get('project') or '?'}")
        lines.append(f" \033[36mSTARTED\033[0m  {local_time(selected.get('started'))}     \033[36mSESSION RUNTIME\033[0m  {duration_text(selected.get('runtime_seconds'))}")
        lines.append(f" \033[90mLog thread {selected.get('log_id', selected['session_id'])}  ·  latest record {local_time(selected.get('last_activity'))}\033[0m")
        source_label = "live cumulative snapshot" if selected.get("live_total_usage") else "completed turn records"
        lines.append(f" \033[90mToken totals: {source_label}\033[0m")
        context_now = selected["turns"][-1].get("context_tokens") if selected["turns"] else None
        last_turn = selected["turns"][-1] if selected["turns"] else {}
        context_limit = last_turn.get("context_window") or selected.get("model_context_window")
        context_text = f"{context_now:,}" if isinstance(context_now, (int, float)) else "unavailable"
        limit_text = f"{context_limit:,}" if isinstance(context_limit, (int, float)) else "unavailable"
        context_pct = f" ({context_now / context_limit:.1%})" if isinstance(context_now, (int, float)) and isinstance(context_limit, (int, float)) and context_limit else ""
        lines.append(f" \033[1;34mCONTEXT NOW\033[0m  {context_text} / {limit_text} tokens{context_pct}")
        lines.append("")
        lines.append("\033[90m" + "━" * width + "\033[0m")
        lines.append(f" \033[96mSESSION INPUT Σ\033[0m  {u['input_tokens']:,}   \033[35mCACHED\033[0m  {u['cached_input_tokens']:,}   \033[34mUNCACHED\033[0m  {u['uncached_input_tokens']:,}")
        lines.append(f" \033[32mOUTPUT Σ\033[0m  {u['output_tokens']:,}   \033[95mREASONING Σ\033[0m  {u['reasoning_output_tokens']:,}   \033[33mTOTAL TOKENS Σ\033[0m  {u['total_tokens']:,}")
        lines.append(f" \033[36mTURNS\033[0m  {len(selected['turns'])}     \033[32mTOOLS\033[0m  {sum(selected['tools'].values())}     \033[93mCOMPACTIONS\033[0m  {selected['compaction_events']}     \033[36mQUOTA CHANGES\033[0m  {len(selected['quota_changes'])}")
        lines.append("")
        lines.append("\033[1;36m PER-TURN TOKEN USAGE\033[0m")
        headers = ["TURN", "STARTED (LOCAL)", "TURN INPUT Σ", "CACHED Σ", "UNCACHED Σ", "OUTPUT Σ", "REASON Σ", "RUNTIME", "CTX USED", "CTX %", "CTX Δ", "COMPACTION"]
        quota_lines = format_quota(selected["quota_changes"][-1]["limits"]) if selected["quota_changes"] else []
        turn_rows = detail_page_size(selected, height)
        max_offset = max(0, len(selected["turns"]) - turn_rows)
        turn_offset = min(turn_offset, max_offset)
        if len(selected["turns"]) > turn_rows:
            first = turn_offset + 1
            last = min(len(selected["turns"]), turn_offset + turn_rows)
            lines.append(f" Showing turns {first:,}–{last:,} of {len(selected['turns']):,}  ·  ↑ older  ↓ newer")
        visible_turns = selected["turns"][turn_offset:turn_offset + turn_rows]
        table_rows = []
        for turn in visible_turns:
            v = turn["usage"]
            inp, cached = v.get("input_tokens"), v.get("cached_input_tokens")
            uncached = max(0, inp-cached) if isinstance(inp, (int,float)) and isinstance(cached, (int,float)) else None
            fmt = lambda n: f"{n:,}" if isinstance(n, (int,float)) else "—"
            marker = "◆ COMPACTED" if turn.get("compacted") else "—"
            limit = turn.get("context_window") or selected.get("model_context_window")
            context_pct = f"{turn['context_tokens'] / limit:.1%}" if isinstance(turn.get("context_tokens"), (int, float)) and isinstance(limit, (int, float)) and limit else "—"
            table_rows.append([turn["turn_id"][:12], local_epoch(turn.get("started_at")), fmt(inp), fmt(cached), fmt(uncached),
                               fmt(v.get("output_tokens")), fmt(v.get("reasoning_output_tokens")),
                               duration_text(turn.get("runtime_seconds")), fmt(turn.get("context_tokens")),
                               context_pct, fmt(turn.get("context_growth")), marker])
        widths = [max(len(header), *(len(row[i]) for row in table_rows)) for i, header in enumerate(headers)]
        group_breaks = {1, 4, 6, 7, 9}
        separator_width = lambda i: 3 if i in group_breaks else 2
        table_width = sum(widths) + sum(separator_width(i) for i in range(len(widths) - 1))
        inner_width = table_width + 2
        border_color = "\033[90m"
        lines.append(border_color + "┌" + "─" * inner_width + "┐\033[0m")
        header_parts = []
        for i, header in enumerate(headers):
            header_parts.append(f"\033[1;34m{header.ljust(widths[i])}\033[0m")
            if i < len(headers) - 1:
                header_parts.append(" \033[90m│\033[0m " if i in group_breaks else "  ")
        lines.append(border_color + "│\033[0m " + "".join(header_parts) + " " + border_color + "│\033[0m")
        lines.append(border_color + "├" + "─" * inner_width + "┤\033[0m")
        column_colors = ("90", "36", "38;5;208", "32", "31", "32", "95", "33", "96", "36", "38;5;208", "93")
        for turn, cells in zip(visible_turns, table_rows):
            padded = [cells[i].ljust(widths[i]) if i in (0, 1, 11) else cells[i].rjust(widths[i]) for i in range(len(cells))]
            row_parts = []
            for i, cell in enumerate(padded):
                if turn.get("compacted") and i == 11:
                    row_parts.append(f"\033[1;30;43m{cell}\033[0m")
                else:
                    row_parts.append(f"\033[1;{column_colors[i]}m{cell}\033[0m")
                if i < len(cells) - 1:
                    row_parts.append(" \033[90m│\033[0m " if i in group_breaks else "  ")
            row_text = border_color + "│\033[0m " + "".join(row_parts) + " " + border_color + "│\033[0m"
            lines.append(row_text)
        lines.append(border_color + "└" + "─" * inner_width + "┘\033[0m")
        if selected["tools"]:
            lines.append(" \033[1;35mTOOLS\033[0m  " + fit(", ".join(f"{k}={v}" for k,v in selected["tools"].items()), width-10))
        if selected["quota_changes"]:
            lines.append(" \033[1;33mLATEST QUOTA\033[0m")
            for quota_line in quota_lines:
                lines.append("   \033[96m" + fit(quota_line, width-4) + "\033[0m")
        lines.append("\033[90m" + "━" * width + "\033[0m")
        lines.append(f" ◆ = compaction record tied to this turn   ↑↓ PgUp/PgDn scroll   Home/End jump   Backspace back   Space {live_state.lower()}   q quit")
        sys.stdout.write("\n".join(lines[:height]) + "\033[0m\033[J")
        sys.stdout.flush()
        return visible, session_index

    lines = ["\033[H\033[2J", f"\033[1;96m  CODEXSTATS  \033[0m  \033[1mSession activity\033[0m  \033[90m│\033[0m  {len(sessions)} logs  \033[90m│\033[0m  {len(projects)-1} projects"]
    lines.append("\033[90m" + "━" * width + "\033[0m")
    lines.append("\033[1;34m PROJECTS" + " " * max(0, left_width - 9) + "\033[0m│\033[1;34m SESSIONS" + " " * max(0, right_width - 9) + "\033[0m")
    visible_rows = max(1, height - 12)
    proj_start = max(0, project_index - visible_rows + 1)
    sess_start = max(0, session_index - visible_rows + 1)
    for row in range(visible_rows):
        pi, si = proj_start + row, sess_start + row
        project_cursor = "❯ " if focus == "projects" and pi == project_index else "  "
        ptext = (project_cursor + fit(projects[pi], left_width - 3)) if pi < len(projects) else ""
        if si < len(visible):
            s = visible[si]
            session_cursor = "❯" if focus == "sessions" and si == session_index else ("●" if s["active"] else "·")
            label = f"{session_cursor} {local_time_short(s.get('started'))}  {duration_text(s.get('runtime_seconds')):>7}  {s.get('log_id', s['session_id'])[:12]}  {len(s['turns']):>3} turns"
            row_width = right_width - 2
            if project_index == 0:
                project_name = Path(s.get("project") or "?").name or s.get("project") or "?"
                suffix = "  │ " + project_name
                label = fit(label, max(1, row_width - len(suffix))) + fit(suffix, row_width - min(len(label), max(1, row_width - len(suffix))))
            stext = fit(label, row_width)
        else:
            stext = ""
        pcolor = "\033[1;93m" if focus == "projects" and pi == project_index else "\033[36m"
        scolor = "\033[1;93m" if focus == "sessions" and si == session_index else ("\033[32m" if si < len(visible) and visible[si]["active"] else "\033[90m")
        lines.append(f"{pcolor}{ptext:<{left_width}}\033[0m│{scolor} {stext:<{right_width-1}}\033[0m")
    lines.append("\033[90m" + "━" * width + "\033[0m")
    if selected:
        t = display_totals(selected)
        status = "LIVE" if selected["active"] else "IDLE"
        status_color = "32" if selected["active"] else "90"
        lines.append(f" \033[1;{status_color}m {status} \033[0m  \033[36m{fit(selected.get('project') or '?', width-20)}\033[0m")
        lines.append(f" \033[96mINPUT\033[0m {t['input_tokens']:>10,}   \033[35mCACHED\033[0m {t['cached_input_tokens']:>10,}   \033[34mUNCACHED\033[0m {t['uncached_input_tokens']:>10,}   \033[32mOUTPUT\033[0m {t['output_tokens']:>9,}   \033[95mREASON\033[0m {t['reasoning_output_tokens']:>8,}")
        lines.append(f" \033[33mRUNTIME\033[0m {duration_text(selected.get('runtime_seconds')):>8}   \033[36mTURNS\033[0m {len(selected['turns']):>5}   \033[32mTOOLS\033[0m {sum(selected['tools'].values()):>5}   \033[93mCOMPACTIONS\033[0m {selected['compaction_events']:>3}")
        context_now = selected["turns"][-1].get("context_tokens") if selected["turns"] else None
        last_turn = selected["turns"][-1] if selected["turns"] else {}
        context_limit = last_turn.get("context_window") or selected.get("model_context_window")
        lines.append(f" \033[1;34mCONTEXT NOW\033[0m {context_now:,} / {context_limit:,} tokens" if isinstance(context_now, (int,float)) and isinstance(context_limit, (int,float)) else " \033[1;34mCONTEXT NOW\033[0m unavailable")
        lines.append("\033[1;34m RECENT TURNS\033[0m")
        lines.append("\033[1;34m TURN           TURN INPUT Σ   CTX USED    CTX %    CTX Δ\033[0m")
        for turn in selected["turns"][-max(0, height-11):]:
            u = turn["usage"]
            fmt = lambda n: f"{n:,}" if isinstance(n, (int,float)) else "—"
            limit = turn.get("context_window") or context_limit
            pct = f"{turn['context_tokens'] / limit:.1%}" if isinstance(turn.get("context_tokens"), (int,float)) and isinstance(limit, (int,float)) and limit else "—"
            lines.append(f"\033[90m {turn['turn_id'][:12]:12}\033[0m \033[96m{fmt(u.get('input_tokens')):>13}\033[0m \033[36m{fmt(turn.get('context_tokens')):>10}\033[0m \033[1;34m{pct:>8}\033[0m {fmt(turn.get('context_growth')):>8}")
    else:
        lines.append("No session logs found for this selection.")
    lines = lines[:height-2]
    lines.append("\033[90m" + "─" * width + "\033[0m")
    state = "paused" if paused else "watching logs · refresh 2s"
    lines.append(f" \033[1;33m↑↓\033[0m move  \033[1;33mPgUp/Dn\033[0m page  \033[1;33mHome/End\033[0m bounds  \033[1;33m←→\033[0m pane  \033[1;33mEnter\033[0m select  \033[1;33mSpace\033[0m {state}  \033[1;33mr\033[0m refresh  \033[1;31mq\033[0m quit")
    sys.stdout.write("\n".join(lines) + "\033[0m\033[J")
    sys.stdout.flush()
    return visible, session_index


def run_tui(sessions, refresh=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("--tui requires an interactive terminal")
    if os.name != "nt":
        import termios
        import tty
    projects = ["All projects"] + sorted({s["project"] for s in sessions if s.get("project")})
    project_index = session_index = 0
    focus, paused = "sessions", False
    detail, turn_offset = False, 0
    follow_tail = False
    visible = []
    force_refresh = False
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd) if os.name != "nt" else None
    if os.name != "nt":
        tty.setcbreak(fd)
    sys.stdout.write("\033[?1049h\033[?25l")
    try:
        while True:
            if refresh and not paused:
                previous_project = projects[project_index]
                selected_file = visible[session_index]["file"] if visible and session_index < len(visible) else None
                sessions = refresh(force_refresh, selected_file)
                force_refresh = False
                projects = ["All projects"] + sorted({s["project"] for s in sessions if s.get("project")})
                project_index = projects.index(previous_project) if previous_project in projects else 0
                project_value = None if project_index == 0 else projects[project_index]
                visible = [s for s in sessions if project_value is None or s.get("project") == project_value]
                if selected_file and any(s["file"] == selected_file for s in visible):
                    session_index = next(i for i, s in enumerate(visible) if s["file"] == selected_file)
                    if detail:
                        selected_session = visible[session_index]
                        last_offset = max(0, len(selected_session["turns"]) - detail_page_size(selected_session, shutil.get_terminal_size((100, 30)).lines))
                        turn_offset = last_offset if follow_tail else min(turn_offset, last_offset)
                else:
                    session_index = min(session_index, max(0, len(visible) - 1))
                    if detail:
                        detail, turn_offset, follow_tail = False, 0, False
            width, height = shutil.get_terminal_size((100, 30))
            visible, session_index = dashboard(sessions, project_index, session_index, focus, paused, width, height, detail, turn_offset)
            key = read_key(2 if not paused else 60)
            if key == "q":
                break
            if key == "left":
                if not detail:
                    focus = "projects"
            elif key == "right":
                if not detail:
                    focus = "sessions"
            elif key in ("enter", "backspace"):
                if detail:
                    detail, turn_offset, follow_tail = False, 0, False
                elif focus == "projects":
                    focus = "sessions"
                elif key == "enter" and visible:
                    detail = True
                    selected_session = visible[session_index]
                    turn_offset = max(0, len(selected_session["turns"]) - detail_page_size(selected_session, shutil.get_terminal_size((100, 30)).lines))
                    follow_tail = True
            elif key == "up":
                if detail:
                    turn_offset = max(0, turn_offset - 1)
                    follow_tail = False
                elif focus == "projects":
                    project_index = max(0, project_index - 1)
                    session_index = 0
                else:
                    session_index = max(0, session_index - 1)
            elif key == "down":
                if detail:
                    selected_session = visible[session_index] if visible else None
                    last_offset = max(0, len(selected_session["turns"]) - detail_page_size(selected_session, height)) if selected_session else 0
                    turn_offset = min(turn_offset + 1, last_offset)
                    follow_tail = turn_offset >= last_offset
                elif focus == "projects":
                    project_index = min(len(projects) - 1, project_index + 1)
                    session_index = 0
                else:
                    session_index = min(max(0, len(visible) - 1), session_index + 1)
            elif key in ("home", "end", "pageup", "pagedown"):
                page = max(1, height - 12)
                if detail:
                    selected_session = visible[session_index] if visible else None
                    last_offset = max(0, len(selected_session["turns"]) - detail_page_size(selected_session, height)) if selected_session else 0
                    if key == "home":
                        turn_offset = 0
                        follow_tail = False
                    elif key == "end":
                        turn_offset = last_offset
                        follow_tail = True
                    elif key == "pageup":
                        turn_offset = max(0, turn_offset - page)
                        follow_tail = False
                    else:
                        turn_offset = min(last_offset, turn_offset + page)
                        follow_tail = turn_offset >= last_offset
                elif focus == "projects":
                    if key == "home": project_index = 0
                    elif key == "end": project_index = len(projects) - 1
                    elif key == "pageup": project_index = max(0, project_index - page)
                    else: project_index = min(len(projects) - 1, project_index + page)
                    session_index = 0
                else:
                    if key == "home": session_index = 0
                    elif key == "end": session_index = max(0, len(visible) - 1)
                    elif key == "pageup": session_index = max(0, session_index - page)
                    else: session_index = min(max(0, len(visible) - 1), session_index + page)
            elif key == "space":
                paused = not paused
            elif key == "r":
                force_refresh = True
    finally:
        if os.name != "nt":
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?25h\033[?1049l")
        sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--logs", type=Path, default=Path.home() / ".codex" / "sessions", help="Codex sessions directory")
    ap.add_argument("--session", help="match session ID or log filename (substring)")
    ap.add_argument("--project", help="match project working directory (substring, case-insensitive)")
    ap.add_argument("--since", help="include sessions on/after YYYY-MM-DD")
    ap.add_argument("--until", help="include sessions on/before YYYY-MM-DD")
    ap.add_argument("--discover", "--list", choices=("projects", "sessions", "all"), nargs="?", const="all",
                    help="list available projects, sessions, or both instead of a usage report")
    ap.add_argument("--tui", action="store_true", help="browse projects and sessions interactively")
    ap.add_argument("--json", dest="json_file", nargs="?", const="-", help="write JSON to file (or stdout if omitted)")
    args = ap.parse_args()
    file_cache = {}
    sessions = scan_sessions(args, file_cache)
    if args.tui:
        if args.discover or args.json_file:
            ap.error("--tui cannot be combined with --discover or --json")
        run_tui(sessions, refresh=lambda force=False, selected=None: scan_sessions(
            args, file_cache, force, (selected,) if selected else ()))
        return
    if args.discover:
        projects = sorted({s["project"] for s in sessions if s.get("project")})
        if args.json_file:
            found = {}
            if args.discover in ("projects", "all"):
                found["projects"] = projects
            if args.discover in ("sessions", "all"):
                found["sessions"] = [{"session_id": s["session_id"], "project": s.get("project"),
                                      "started": s.get("started"), "file": s["file"]} for s in sessions]
            rendered = json.dumps(found, indent=2, ensure_ascii=False)
            if args.json_file == "-": print(rendered)
            else: Path(args.json_file).write_text(rendered + "\n", encoding="utf-8")
            return
        if args.discover in ("projects", "all"):
            print(f"Projects ({len(projects)}):")
            for project in projects:
                print(f"  {project}")
        if args.discover in ("sessions", "all"):
            print(f"Sessions ({len(sessions)}):")
            for s in sessions:
                print(f"  {s['session_id']}  {(s.get('started') or '')[:10]}  {s.get('project') or '?'}")
        return
    for s in sessions:
        s["totals"] = totals(s["turns"])
    report = {"sessions": sessions, "session_count": len(sessions), "totals": totals([t for s in sessions for t in s["turns"]])}
    if args.json_file:
        rendered = json.dumps(report, indent=2, ensure_ascii=False)
        if args.json_file == "-": print(rendered)
        else: Path(args.json_file).write_text(rendered + "\n", encoding="utf-8")
        return
    if not sessions:
        print("No matching Codex sessions found.")
        return
    print(f"Codex sessions: {len(sessions)}")
    print("SESSION  DATE / PROJECT  TURNS  INPUT (CACHED / UNCACHED)  OUTPUT  REASONING  GROWTH  TOOLS  COMPACTIONS")
    for s in sessions:
        x = s["totals"]
        growth = [t["context_growth"] for t in s["turns"] if t["context_growth"] is not None]
        growth_text = f"{sum(growth):+}" if growth else "—"
        print(f"{s['session_id'][:12]}{' *' if s['active'] else ''}  {(s.get('started') or '')[:10]} / {s.get('project') or '?'}  {len(s['turns'])}  {x['input_tokens']} ({x['cached_input_tokens']} / {x['uncached_input_tokens']})  {x['output_tokens']}  {x['reasoning_output_tokens']}  {growth_text}  {sum(s['tools'].values())}  {s['compaction_events']}")
        for turn in s["turns"]:
            u = turn["usage"]
            print(f"  turn {turn['turn_id'][:12]}: in {u.get('input_tokens','?')} (cached {u.get('cached_input_tokens','?')}, uncached {max(0,u.get('input_tokens',0)-u.get('cached_input_tokens',0)) if 'input_tokens' in u else '?'})  out {u.get('output_tokens','?')}  reasoning {u.get('reasoning_output_tokens','?')}  context Δ {turn['context_growth'] if turn['context_growth'] is not None else '—'}")
        if s["quota_changes"]: print(f"  quota snapshots/changes: {len(s['quota_changes'])}")
        if s["tools"]: print("  tools: " + ", ".join(f"{k}={v}" for k,v in s["tools"].items()))
    x = report["totals"]
    print(f"TOTAL  input {x['input_tokens']} (cached {x['cached_input_tokens']}, uncached {x['uncached_input_tokens']})  output {x['output_tokens']}  reasoning {x['reasoning_output_tokens']}  total {x['total_tokens']}")


if __name__ == "__main__":
    main()
