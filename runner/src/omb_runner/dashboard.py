"""Interactive terminal dashboard (`omb-runner watch` / `omb-runner list --watch`)."""
from contextlib import closing
from datetime import datetime
import json
import os
import stat
from pathlib import Path
import sqlite3
import sys
import time

from .config import RunnerConfig
from . import store

PIPELINE_ORDER = [
    ("INIT", "INIT"),
    ("PLAN_VALIDATED", "PLAN"),
    ("MODEL_SELECTED", "MODEL"),
    ("EXECUTING", "EXEC"),
    ("VERIFYING", "VERIFY"),
    ("GATING", "GATE"),
    ("DONE", "DONE"),
]

_STAGE_RANK = {name: idx for idx, (name, _) in enumerate(PIPELINE_ORDER)}
_STAGE_RANK["DELIVER_SYNC"] = _STAGE_RANK["MODEL_SELECTED"]
_STAGE_RANK["DELIVER_PREPUSH"] = _STAGE_RANK["EXECUTING"]
_STAGE_RANK["DELIVER_PUSH"] = _STAGE_RANK["EXECUTING"]
_STAGE_RANK["DELIVER_PUBLISH"] = _STAGE_RANK["GATING"]


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "-"
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {rem:02d}s"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}h {rem_m:02d}m"


def format_timestamp(ts: int | None, *, now: int | None = None) -> str:
    if not ts:
        return "-"
    dt = datetime.fromtimestamp(int(ts))
    cur = datetime.fromtimestamp(int(now if now is not None else time.time()))
    if dt.date() == cur.date():
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%m-%d %H:%M")


def _connect_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file() or db_path.is_symlink():
        return None
    return store.connect(db_path, read_only=True)


def _infer_verifiers(state: str, ctx: dict, attempts: list[dict]) -> list[dict]:
    specs = list(ctx.get("verification_specs") or [])
    if not specs and ctx.get("verification_roles"):
        specs = [{"role": r, "strategy": "standard"} for r in ctx["verification_roles"]]
    results = ctx.get("verification_results") or {}
    out: list[dict] = []
    running_assigned = False
    for spec in specs:
        role = spec.get("role", "verifier")
        strategy = spec.get("strategy", "standard")
        vr = results.get(role)
        if isinstance(vr, dict):
            status = str(vr.get("verdict") or "done")
            findings_count = len(vr.get("findings") or [])
        elif state == "VERIFYING" and not running_assigned:
            status = "running"
            findings_count = 0
            running_assigned = True
        else:
            status = "pending"
            findings_count = 0
        out.append({
            "role": role,
            "strategy": strategy,
            "status": status,
            "findings_count": findings_count,
        })
    return out


def _infer_current_step(run: dict, ctx: dict, verifiers: list[dict], attempts: list[dict], now: int) -> str:
    state = run["state"]
    if state == "VERIFYING":
        running = [v for v in verifiers if v["status"] == "running"]
        if running:
            v = running[0]
            return f"{v['role']} ({v['strategy']})"
        return "VERIFYING"
    if state == "EXECUTING":
        cands = ctx.get("candidates") or []
        idx = ctx.get("active_candidate_idx", 0)
        if isinstance(idx, int) and 0 <= idx < len(cands):
            return f"exec · {cands[idx].get('id', '?')}"
        if attempts:
            last = attempts[-1]
            if last.get("profile_id"):
                return f"exec · {last['profile_id']}"
        return "exec"
    if state == "PAUSED_QUOTA":
        ra = run.get("resume_after")
        if isinstance(ra, int) and ra > now:
            return f"quota ({format_duration(ra - now)} left)"
        return "quota (due)"
    if state == "PAUSED_APPROVAL":
        return str(run.get("pause_reason") or "awaiting_approval")
    if state in ("DONE", "BLOCKED", "FAILED", "CANCELLED"):
        if attempts:
            last = attempts[-1]
            return f"{last.get('step_name')}:{last.get('status')}"
        return state.lower()
    return state


def _list_reports(config: RunnerConfig, run_id: str) -> list[str]:
    rdir = config.state_dir / "runs" / run_id / "reports"
    try:
        return sorted(p.name for p in rdir.iterdir() if p.is_file())
    except OSError:
        return []


def _read_latest_log_tail(config: RunnerConfig, run_id: str, max_lines: int = 8) -> tuple[str | None, list[str]]:
    ldir = config.state_dir / "runs" / run_id / "logs"
    try:
        entries = list(ldir.iterdir())
    except OSError:
        return None, []
    candidates = []
    for path in entries:
        try:
            info = path.stat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size:
            candidates.append((info.st_mtime_ns, path))
    # gc-runs can prune a log at any point, including after the stat.
    for _, path in sorted(candidates, reverse=True):
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 4096))
                raw = stream.read(4096).decode("utf-8", errors="replace")
        except OSError:
            continue
        lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
        return path.name, lines[-max_lines:]
    return None, []


def _build_run_item(config: RunnerConfig, row: sqlite3.Row, attempts: list[dict], transitions: list[dict], now: int, *, include_log_tail: bool = False) -> dict:
    run = dict(row)
    try:
        ctx = json.loads(run.get("context_json") or "{}")
    except ValueError:
        ctx = {}
    state = run["state"]
    is_active = state not in store.TERMINAL_STATES
    is_paused = state in store.PAUSED_STATES
    stalled = store.is_run_stalled(run, now=now)
    end_ts = now if (is_active and not is_paused) else (run["updated_at"] or now)
    elapsed_sec = max(0, int(end_ts) - int(run["created_at"]))
    verifiers = _infer_verifiers(state, ctx, attempts)
    done_v = sum(1 for v in verifiers if v["status"] not in ("pending", "running"))
    current_step = _infer_current_step(run, ctx, verifiers, attempts, now)
    repo_name = Path(run["repo_root"]).name if run.get("repo_root") else "-"
    item = {
        "run_id": run["run_id"],
        "plan_id": run["plan_id"],
        "task_id": run["task_id"],
        "repo_root": run["repo_root"],
        "repo_name": repo_name,
        "state": state,
        "is_active": is_active,
        "is_paused": is_paused,
        "stalled": stalled,
        "owner_pid": run.get("owner_pid"),
        "heartbeat_at": run.get("heartbeat_at"),
        "retry_count": run["retry_count"],
        "max_retries": run["max_retries"],
        "pause_reason": run["pause_reason"],
        "resume_after": run["resume_after"],
        "created_at": run["created_at"],
        "updated_at": run["updated_at"],
        "elapsed_sec": elapsed_sec,
        "current_step": current_step,
        "verifiers": verifiers,
        "verifications_done": done_v,
        "verifications_total": len(verifiers),
        "attempts": attempts,
        "transitions": transitions,
        "reports": _list_reports(config, run["run_id"]),
        "question": ctx.get("question"),
        "gate_summary": ctx.get("gate_summary"),
    }
    if include_log_tail:
        log_name, tail_lines = _read_latest_log_tail(config, run["run_id"])
        item["latest_log_name"] = log_name
        item["latest_log_tail"] = tail_lines
    return item


def collect_runs_snapshot(
    config: RunnerConfig,
    *,
    active_only: bool = False,
    state_filter: str | None = None,
    run_id: str | None = None,
    include_log_tail: bool = False,
    now: int | None = None,
) -> dict:
    cur = int(time.time()) if now is None else int(now)
    conn = _connect_ro(config.db_path)
    if conn is None:
        return {
            "db_exists": False,
            "observed_at": cur,
            "counts": {"active": 0, "paused": 0, "done": 0, "blocked": 0, "total": 0},
            "runs": [],
        }

    with closing(conn):
        if run_id is not None:
            rows = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchall()
        elif state_filter:
            rows = conn.execute("SELECT * FROM runs WHERE state = ? ORDER BY updated_at DESC", (state_filter,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM runs ORDER BY updated_at DESC").fetchall()

        # Totals describe the selected state before hiding completed runs.
        states = [r["state"] for r in rows]
        counts = {
            "active": sum(s not in store.TERMINAL_STATES and s not in store.PAUSED_STATES for s in states),
            "paused": sum(s in store.PAUSED_STATES for s in states),
            "done": states.count("DONE"),
            "blocked": states.count("BLOCKED") + states.count("FAILED"),
            "total": len(rows),
        }
        if active_only:
            rows = [r for r in rows if r["state"] not in store.TERMINAL_STATES]
        run_ids = [r["run_id"] for r in rows]
        attempts_by_run: dict[str, list[dict]] = {rid: [] for rid in run_ids}
        transitions_by_run: dict[str, list[dict]] = {rid: [] for rid in run_ids}

        # One variable per run. Keep each run's history together and use the
        # same read transaction for every batch.
        batch_size = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        for start in range(0, len(run_ids), batch_size):
            batch = run_ids[start:start + batch_size]
            placeholders = ",".join("?" for _ in batch)
            for arow in conn.execute(
                f"SELECT id, run_id, step_name, attempt, executor, profile_id, model, quota_group, "
                f"exit_code, status, started_at, finished_at FROM step_attempts "
                f"WHERE run_id IN ({placeholders}) ORDER BY id ASC",
                batch,
            ):
                d = dict(arow)
                d["duration_sec"] = (
                    max(0, int(d["finished_at"]) - int(d["started_at"]))
                    if d["finished_at"] is not None and d["started_at"] is not None
                    else None
                )
                attempts_by_run[d["run_id"]].append(d)

            for trow in conn.execute(
                f"SELECT seq, run_id, at, from_state, to_state, reason FROM transition_events "
                f"WHERE run_id IN ({placeholders}) ORDER BY seq ASC",
                batch,
            ):
                td = dict(trow)
                transitions_by_run[td["run_id"]].append(td)

    items = [
        _build_run_item(
            config,
            row,
            attempts_by_run[row["run_id"]],
            transitions_by_run[row["run_id"]],
            cur,
            include_log_tail=include_log_tail,
        )
        for row in rows
    ]

    # Sort: actively running first, then paused, then newest updated_at desc
    def _sort_key(item: dict):
        bucket = 0 if (item["is_active"] and not item["is_paused"]) else (1 if item["is_paused"] else 2)
        return (bucket, -int(item["updated_at"] or 0), item["run_id"])

    items.sort(key=_sort_key)
    return {
        "db_exists": True,
        "observed_at": cur,
        "counts": counts,
        "runs": items,
    }


def _status_icon(state: str) -> str:
    if state == "DONE":
        return "✓"
    if state in ("BLOCKED", "FAILED"):
        return "✕"
    if state == "CANCELLED":
        return "⊘"
    if state in store.PAUSED_STATES:
        return "⏸"
    return "●"


def _pipeline_strip(item: dict) -> str:
    state = item["state"]
    visited = {t["to_state"] for t in item.get("transitions", [])} | {t["from_state"] for t in item.get("transitions", [])}
    visited.add(state)
    cur_rank = _STAGE_RANK.get(state, -1)
    parts: list[str] = []
    for stage_key, short_label in PIPELINE_ORDER:
        idx = _STAGE_RANK[stage_key]
        if state == stage_key:
            mark = "✓" if state == "DONE" else "●"
        elif cur_rank > idx and stage_key in visited:
            mark = "✓"
        elif stage_key in visited and state in ("BLOCKED", "FAILED", "CANCELLED", "PAUSED_QUOTA", "PAUSED_APPROVAL"):
            mark = "✓"
        else:
            mark = "○"
        parts.append(f"[{mark} {short_label}]")
    return " → ".join(parts)


def _quality_line():
    """Optional, read-only trend. Only render bounded numbers and constant labels."""
    path = os.getenv("OMB_DECISION_REPORT")
    if not path:
        return None
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 2_000_000:
                return None
            data = json.loads(f.read(2_000_000))
        if data.get("schema_version") != 1:
            return None
        for mode in ("live", "shadow", "fixture"):
            key = "selector/"+mode
            rows = data["fixed_trends"].get(key, [])[-3:]
            if not rows:
                continue
            if any(type(row["n"]) is not int or not 0 < row["n"] <= 5000 or
                   any(type(row[k]) not in (int,float) or not 0 <= row[k] <= 1
                       for k in ("baseline", "candidate")) for row in rows):
                return None
            label = mode.upper()
            if mode != "fixture" and data["latest"][key]["independent"] is not True:
                label += "/SYNTHETIC"
            def series(k):
                return " → ".join(f"{r[k]:.0%}" for r in rows)
            return (f" Decision [{label}] fixed n={rows[-1]['n']}  "
                    f"Gemini {series('baseline')}  candidate {series('candidate')}")
    except (KeyError, TypeError, ValueError, OSError, AttributeError, RecursionError):
        return None


def _filter_label(active_only, state_filter):
    if state_filter:
        return ("ACTIVE " if active_only else "") + f"STATE={state_filter!r}"
    return "ACTIVE ONLY" if active_only else "ALL RUNS"


def render_list_lines(snapshot: dict, *, active_only: bool = False, state_filter: str | None = None) -> list[str]:
    now = snapshot["observed_at"]
    c = snapshot["counts"]
    mode = _filter_label(active_only, state_filter)
    lines = [
        f"omb-runner dashboard  |  {mode}  |  active={c['active']} paused={c['paused']} done={c['done']} blocked={c['blocked']}  |  {format_timestamp(now, now=now)}",
        "-" * 104,
    ]
    trend = _quality_line()
    if trend:
        lines.append(trend)
    if not snapshot["db_exists"]:
        lines.append("  (runner DB not initialized yet — start a run with `omb-runner start ...`)")
        return lines
    runs = snapshot["runs"]
    if not runs:
        lines.append("  (no matching runs)")
        return lines

    lines.append(f"  {'ST':2}  {'RUN_ID':28}  {'STATE':15}  {'STEP':26}  {'STARTED':11}  {'ELAPSED':8}  {'R':3}")
    lines.append("  " + "-" * 100)
    for r in runs:
        icon = _status_icon(r["state"])
        started = format_timestamp(r["created_at"], now=now)
        elapsed = format_duration(r["elapsed_sec"])
        retry = f"{r['retry_count']}/{r['max_retries']}"
        stalled_tag = "  [STALLED]" if r.get("stalled") else ""
        lines.append(
            f"  {icon:2}  {r['run_id'][:28]:28}  {r['state'][:15]:15}  {r['current_step'][:26]:26}  {started:11}  {elapsed:8}  {retry:3}{stalled_tag}"
        )
    return lines


def render_detail_lines(item: dict, *, now: int) -> list[str]:
    stalled_tag = "  [STALLED]" if item.get("stalled") else ""
    lines = [
        f"Run Detail: {item['run_id']}   [{_status_icon(item['state'])} {item['state']}]{stalled_tag}",
        "-" * 104,
        f"  Task:     {item['task_id']}  (plan: {item['plan_id']})",
        f"  Repo:     {item['repo_root']}",
        f"  Timing:   started {format_timestamp(item['created_at'], now=now)}  |  elapsed {format_duration(item['elapsed_sec'])}  |  retry {item['retry_count']}/{item['max_retries']}",
        f"  Step:     {item['current_step']}",
    ]
    if item.get("pause_reason"):
        extra = ""
        if item.get("resume_after"):
            rem = max(0, int(item["resume_after"]) - now)
            extra = f" (resume in {format_duration(rem)})"
        lines.append(f"  Paused:   {item['pause_reason']}{extra}")
    if item.get("question"):
        lines.append(f"  Question: {item['question']}")

    lines.extend([
        "",
        "  Pipeline: " + _pipeline_strip(item),
    ])

    verifiers = item.get("verifiers") or []
    if verifiers:
        lines.extend(["", "  Verifiers:"])
        for v in verifiers:
            st = v["status"].upper()
            fc = f" ({v['findings_count']} findings)" if v["findings_count"] else ""
            lines.append(f"    - {v['role']:16} [{v['strategy']:18}] : {st}{fc}")

    attempts = item.get("attempts") or []
    if attempts:
        lines.extend(["", "  Attempts:"])
        lines.append(f"    {'#':3}  {'STEP':30}  {'EXEC/PROFILE':24}  {'STATUS':12}  {'RC':3}  {'START':8}  {'DUR':7}")
        for a in attempts[-12:]:
            who = f"{a.get('executor') or '-'}/{a.get('profile_id') or '-'}"
            rc = "-" if a.get("exit_code") is None else str(a["exit_code"])
            lines.append(
                f"    {a['attempt']:<3}  {str(a['step_name'])[:30]:30}  {who[:24]:24}  {str(a['status'])[:12]:12}  {rc:3}  {format_timestamp(a.get('started_at'), now=now):8}  {format_duration(a.get('duration_sec')):7}"
            )

    reports = item.get("reports") or []
    if reports:
        lines.extend(["", "  Reports:  " + ", ".join(reports)])

    if item.get("latest_log_name"):
        lines.extend(["", f"  Latest Log Tail ({item['latest_log_name']}):"])
        for lline in item.get("latest_log_tail") or []:
            lines.append("    " + lline[:100])

    if item["state"] == "PAUSED_APPROVAL":
        lines.extend(["", f"  Next:     omb-runner approve --run-id {item['run_id']} --run-now"])
    elif item["state"] == "PAUSED_QUOTA":
        lines.extend(["", f"  Next:     omb-runner resume --run-id {item['run_id']}  (or wait for LaunchAgent)"])
    elif item.get("stalled"):
        lines.extend(["", f"  Next:     omb-runner recover --run-id {item['run_id']} --action cancel"])

    return lines


def _safe_addnstr(win, y: int, x: int, text: str, max_len: int, attr: int = 0) -> None:
    if max_len <= 0:
        return
    try:
        win.addnstr(y, x, text, max_len, attr)
    except Exception:
        pass


def _run_curses(config: RunnerConfig, *, initial_run_id: str | None, active_only: bool, interval: float,
                state_filter: str | None = None) -> int:
    import curses

    def _loop(stdscr) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(True)
        stdscr.keypad(True)

        has_color = False
        if curses.has_colors():
            try:
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_CYAN, -1)    # active
                curses.init_pair(2, curses.COLOR_YELLOW, -1)  # paused
                curses.init_pair(3, curses.COLOR_GREEN, -1)   # done
                curses.init_pair(4, curses.COLOR_RED, -1)     # blocked/failed
                has_color = True
            except curses.error:
                has_color = False

        mode = "detail" if initial_run_id else "list"
        selected_run_id = initial_run_id
        selected_idx = 0
        detail_scroll = 0
        filter_active = active_only
        last_refresh = 0.0
        snapshot = collect_runs_snapshot(config, active_only=filter_active, state_filter=state_filter)
        detail_item = None

        while True:
            now_mono = time.monotonic()
            if now_mono - last_refresh >= interval:
                snapshot = collect_runs_snapshot(config, active_only=filter_active, state_filter=state_filter)
                if mode == "detail" and selected_run_id:
                    ds = collect_runs_snapshot(config, run_id=selected_run_id, include_log_tail=True)
                    detail_item = ds["runs"][0] if ds["runs"] else None
                last_refresh = now_mono

            runs = snapshot["runs"]
            if runs:
                selected_idx = max(0, min(selected_idx, len(runs) - 1))
            else:
                selected_idx = 0

            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()

            if mode == "list":
                c = snapshot["counts"]
                filt_lbl = _filter_label(filter_active, state_filter)
                header = (
                    f" omb-runner watch  |  {filt_lbl}  |  "
                    f"active:{c['active']} paused:{c['paused']} done:{c['done']} blocked:{c['blocked']}  |  "
                    f"{format_timestamp(snapshot['observed_at'], now=snapshot['observed_at'])}"
                )
                _safe_addnstr(stdscr, 0, 0, header, max_x - 1, curses.A_BOLD)
                _safe_addnstr(stdscr, 1, 0, _quality_line() or "─" * max(1, max_x - 1), max_x - 1)

                col_hdr = f"  {'ST':2}  {'RUN_ID':28}  {'STATE':15}  {'STEP':26}  {'STARTED':11}  {'ELAPSED':8}  {'R':3}"
                _safe_addnstr(stdscr, 2, 0, col_hdr, max_x - 1, curses.A_DIM)

                body_rows = max(1, max_y - 5)
                if not runs:
                    msg = "  (runner DB not created yet)" if not snapshot["db_exists"] else "  (no runs matching current filter — press 'a' to toggle)"
                    _safe_addnstr(stdscr, 4, 0, msg, max_x - 1)
                else:
                    start_row = max(0, selected_idx - body_rows + 1)
                    for offset, r in enumerate(runs[start_row:start_row + body_rows]):
                        idx = start_row + offset
                        y = 3 + offset
                        icon = _status_icon(r["state"])
                        stalled_tag = "  [STALLED]" if r.get("stalled") else ""
                        line = (
                            f"  {icon:2}  {r['run_id'][:28]:28}  {r['state'][:15]:15}  "
                            f"{r['current_step'][:26]:26}  {format_timestamp(r['created_at'], now=snapshot['observed_at']):11}  "
                            f"{format_duration(r['elapsed_sec']):8}  {r['retry_count']}/{r['max_retries']}{stalled_tag}"
                        )
                        attr = curses.A_NORMAL
                        if has_color:
                            if r["state"] == "DONE":
                                attr = curses.color_pair(3)
                            elif r["state"] in ("BLOCKED", "FAILED"):
                                attr = curses.color_pair(4)
                            elif r["is_paused"]:
                                attr = curses.color_pair(2)
                            elif r["is_active"]:
                                attr = curses.color_pair(1)
                        if idx == selected_idx:
                            attr |= curses.A_REVERSE
                        _safe_addnstr(stdscr, y, 0, line.ljust(max_x - 1), max_x - 1, attr)

                footer = " [↑/↓ j/k] Select   [Enter] Detail   [a] Toggle Active/All   [r] Refresh   [q] Quit "
                _safe_addnstr(stdscr, max_y - 1, 0, footer, max_x - 1, curses.A_REVERSE)
            else:
                if detail_item is None:
                    lines = [f"Run not found: {selected_run_id}", "", "Press Esc or 'b' to return to list."]
                else:
                    lines = render_detail_lines(detail_item, now=snapshot["observed_at"])
                body_rows = max(1, max_y - 2)
                max_scroll = max(0, len(lines) - body_rows)
                detail_scroll = max(0, min(detail_scroll, max_scroll))
                for offset, line in enumerate(lines[detail_scroll:detail_scroll + body_rows]):
                    attr = curses.A_BOLD if (detail_scroll + offset) == 0 else curses.A_NORMAL
                    _safe_addnstr(stdscr, offset, 0, line, max_x - 1, attr)
                footer = " [Esc/b/←] Back to List   [↑/↓ j/k] Scroll   [r] Refresh   [q] Quit "
                _safe_addnstr(stdscr, max_y - 1, 0, footer, max_x - 1, curses.A_REVERSE)

            stdscr.refresh()

            ch = stdscr.getch()
            if ch == -1:
                time.sleep(0.08)
                continue
            if ch in (ord("q"), ord("Q")):
                return 0
            if ch in (ord("r"), ord("R")):
                last_refresh = 0.0
                continue

            if mode == "list":
                if ch in (curses.KEY_UP, ord("k")):
                    selected_idx = max(0, selected_idx - 1)
                elif ch in (curses.KEY_DOWN, ord("j")):
                    if runs:
                        selected_idx = min(len(runs) - 1, selected_idx + 1)
                elif ch in (ord("a"), ord("A")):
                    filter_active = not filter_active
                    selected_idx = 0
                    last_refresh = 0.0
                elif ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, ord("l")):
                    if runs:
                        selected_run_id = runs[selected_idx]["run_id"]
                        mode = "detail"
                        detail_scroll = 0
                        last_refresh = 0.0
            else:
                if ch in (27, ord("b"), ord("B"), curses.KEY_BACKSPACE, 127, curses.KEY_LEFT, ord("h")):
                    mode = "list"
                    detail_scroll = 0
                    last_refresh = 0.0
                elif ch in (curses.KEY_UP, ord("k")):
                    detail_scroll = max(0, detail_scroll - 1)
                elif ch in (curses.KEY_DOWN, ord("j")):
                    detail_scroll += 1

    return curses.wrapper(_loop)


def run_watch(
    config: RunnerConfig,
    *,
    run_id: str | None = None,
    active_only: bool = False,
    state_filter: str | None = None,
    interval: float = 1.5,
    once: bool = False,
    now_fn=time.time,
) -> int:
    if once or not sys.stdout.isatty() or not sys.stdin.isatty():
        cur = int(now_fn())
        if run_id:
            snap = collect_runs_snapshot(config, run_id=run_id, include_log_tail=True, now=cur)
            if not snap["runs"]:
                print(f"Run not found: {run_id}")
                return 2
            print("\n".join(render_detail_lines(snap["runs"][0], now=cur)))
            return 0
        snap = collect_runs_snapshot(config, active_only=active_only, state_filter=state_filter, now=cur)
        print("\n".join(render_list_lines(snap, active_only=active_only, state_filter=state_filter)))
        return 0

    return _run_curses(config, initial_run_id=run_id, active_only=active_only,
                       state_filter=state_filter, interval=max(0.5, float(interval)))
