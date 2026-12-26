"""Runtime advisory inspection for writing and gate callers."""
from pathlib import Path

from ._reader_preferences import GUIDANCE, NAMES, POLICY, ROLE_POLICY, RULES, VISUAL_POLICY, prompt, scoped
from ._storage import read


def inspect_text(text, config):
    """Best effort only. An unavailable local parser cannot invalidate a manuscript."""
    base = {"policy":POLICY,"advisory_only":True,"call_count":0,"findings":[]}
    try:
        from .study.measure import measure
        if not text.strip():
            return {**base,"status":"empty"}
        syntax = Path(config.typst_lint_bin).resolve().parent
        sink = {}
        output = measure(text,syntax,structure=True,findings_sink=sink)
        graph,roles = output["structure"],output["sentence_roles"]
        return {**base,"status":"inspected","source_sha256":graph["source_sha256"],
                "graph_sha256":graph["graph_sha256"],"role_rows":roles["sentences"],
                "findings":sink["findings"]+output["visual_cues"]["findings"]}
    except Exception:
        # Keep advisory failures separate from hard checks, without copying draft text.
        return {**base,"status":"unavailable"}


def inspect_file(path,config):
    try:
        text = read(path,1 << 20).decode()
    except (OSError,ValueError):
        return {"policy":POLICY,"advisory_only":True,"call_count":0,
                "findings":[],"status":"unavailable"}
    return inspect_text(text,config)


def repair_prompt(text,config,spans):
    if config is None:
        return prompt()
    result = scoped(inspect_text(text,config),spans)
    base = prompt(result["findings"])
    locations = result.get("role_summary",{}).get("examples",[])
    if not locations:
        return base
    cues = [f'L{r["line"]:04d} possible '+", ".join(k for k in NAMES if k in r["roles"])
            for r in locations if any(k in NAMES for k in r["roles"])]
    return "\n".join([base,"Check these tentative sentence roles only within existing targets.",*cues])
