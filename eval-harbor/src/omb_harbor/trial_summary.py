"""Read only trial telemetry from the container's own runner database."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys


def summarize(state_dir: Path, arm: str, model: str, code: int) -> dict:
    summary = dict(arm=arm, model_name=model, exit_code=code, omb_state="UNKNOWN",
                   retry_count=0, run_id=None, selected_profile=None, pause_reason=None)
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
                    attempt = conn.execute(
                        "SELECT profile_id FROM step_attempts "
                        "WHERE run_id = ? AND profile_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (row["run_id"],),
                    ).fetchone()
                    if attempt:
                        selected_profile = attempt["profile_id"]
                summary.update(run_id=row["run_id"], omb_state=row["state"], retry_count=row["retry_count"],
                               pause_reason=row["pause_reason"], selected_profile=selected_profile)
    return summary


if __name__ == "__main__":
    state, path, arm, model, code = sys.argv[1:]
    text = json.dumps(summarize(Path(state), arm, model, int(code)), indent=2)
    Path(path).write_text(text, encoding="utf-8")
    print(text)
