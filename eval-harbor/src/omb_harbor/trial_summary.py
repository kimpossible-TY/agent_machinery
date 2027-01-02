"""Read only trial telemetry from the container's own runner database."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys


def summarize(state_dir: Path, arm: str, model: str, code: int) -> dict:
    summary = dict(arm=arm, model_name=model, exit_code=code, omb_state="UNKNOWN",
                   retry_count=0, run_id=None, selected_profile=None, pause_reason=None,
                   last_transition_reason=None, auth_error=False, last_attempt_error=None)
    db = state_dir / "runner.sqlite3"
    if db.is_file() and not db.is_symlink():
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            row = conn.execute("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()
            if row:
                ctx = json.loads(row["context_json"] or "{}")
                selected_profile = ctx.get("last_exec_profile_id")
                if not selected_profile:
                    try:
                        attempt = conn.execute(
                            "SELECT profile_id FROM step_attempts "
                            "WHERE run_id = ? AND profile_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                            (row["run_id"],),
                        ).fetchone()
                        if attempt:
                            selected_profile = attempt["profile_id"]
                    except sqlite3.OperationalError:
                        pass
                last_transition_reason = None
                try:
                    ev = conn.execute(
                        "SELECT reason FROM transition_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
                        (row["run_id"],),
                    ).fetchone()
                    if ev:
                        last_transition_reason = ev["reason"]
                except sqlite3.OperationalError:
                    pass
                auth_error = last_transition_reason == "all_candidates_auth_error"
                last_attempt_error = None
                try:
                    last_att = conn.execute(
                        "SELECT status, result_json FROM step_attempts WHERE run_id = ? ORDER BY id DESC LIMIT 1",
                        (row["run_id"],),
                    ).fetchone()
                    if last_att:
                        if last_att["status"] == "auth_error":
                            auth_error = True
                        if last_att["status"] != "ok" and last_att["result_json"]:
                            try:
                                att_obj = json.loads(last_att["result_json"])
                                if isinstance(att_obj, dict):
                                    err_val = att_obj.get("error") or att_obj.get("reason")
                                    if isinstance(err_val, str) and err_val.strip():
                                        last_attempt_error = err_val.strip()[:300]
                            except (ValueError, TypeError):
                                pass
                except sqlite3.OperationalError:
                    pass
                summary.update(run_id=row["run_id"], omb_state=row["state"], retry_count=row["retry_count"],
                               pause_reason=row["pause_reason"], selected_profile=selected_profile,
                               last_transition_reason=last_transition_reason, auth_error=auth_error,
                               last_attempt_error=last_attempt_error)
    return summary


if __name__ == "__main__":
    state, path, arm, model, code = sys.argv[1:]
    text = json.dumps(summarize(Path(state), arm, model, int(code)), indent=2)
    Path(path).write_text(text, encoding="utf-8")
    print(text)
