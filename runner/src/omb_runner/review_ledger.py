"""Read-only links from captured observations to explicitly identified causes.

Never infer equivalence from wording, location, duplicate_of or severity. A link
asserts a versioned rule / behavior / counterexample, scoped by the caller's
review lineage. The database retains the only copy of finding text.
"""
from collections import defaultdict
from hashlib import sha256
import re

from .harness_data import _stream

_CAUSE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}(?:/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}){2}")
_REF = re.compile(r"(finder1|finder2|synth)\.([1-9][0-9]{0,3})")


def valid_cause(value):
    return isinstance(value, str) and _CAUSE.fullmatch(value) is not None


def _index(links, source, identity):
    index = {}
    for link in links:
        if (not isinstance(link, dict) or set(link) != {
                "source_id", "identity_sha256", "attempt_id", "ref", "text_sha256", "causes"}
                or not source or source != link["source_id"] or identity != link["identity_sha256"]
                or type(link["attempt_id"]) is not int or not isinstance(link["ref"], str)):
            raise ValueError("invalid or foreign review link")
        ref = _REF.fullmatch(link["ref"])
        causes = link["causes"]
        if not ref or not isinstance(causes, list) or not causes or not all(map(valid_cause, causes)):
            raise ValueError("invalid reference or incomplete cause")
        # Convert once, before filtering duplicates or unsuccessful attempts.
        key = (link["attempt_id"], ref[1], int(ref[2]) - 1)
        if key in index or len(set(causes)) != len(causes):
            raise ValueError("duplicate review link")
        index[key] = (link["text_sha256"], sorted(causes))
    return index


def project(conn, round_id, links=()):
    """Return every observation in one SQLite snapshot, including unresolved ones.

    Links must bind the stream, round identity, attempt, lens, original ordinal
    and text digest. A malformed or stale reference is a caller error. A valid
    reference with unreliable capture remains visible but cannot link a cause.
    """
    row = conn.execute("SELECT * FROM review_rounds WHERE id=?", (round_id,)).fetchone()
    if row is None:
        raise ValueError("unknown review round")
    source = _stream(conn)
    identity = row["identity_sha256"]
    index = _index(links, source, identity)
    sites = defaultdict(list)
    for site in conn.execute("""
            SELECT l.* FROM finding_locations l JOIN review_attempts a USING(attempt_id)
            WHERE a.round_id=? ORDER BY l.attempt_id,l.finding_ordinal,l.ordinal""", (round_id,)):
        path = site["path"]
        sites[site["attempt_id"], site["finding_ordinal"]].append({
            "path_sha256": sha256(path.encode()).hexdigest() if path else None,
            "line": site["line"], "primary": bool(site["representative"]),
            "exact": bool(path and site["confidence"] == "exact" and not site["unresolved_reason"]),
            "basename": bool(path and site["confidence"] == "basename" and not site["unresolved_reason"]),
        })

    observations = []
    for finding in conn.execute("""
            SELECT f.*,a.role,a.status,a.verdict,a.finished_at FROM finding_observations f
            JOIN review_attempts a USING(attempt_id) WHERE a.round_id=?
            ORDER BY f.attempt_id,f.ordinal""", (round_id,)):
        attempt, lens, ordinal = finding["attempt_id"], finding["role"], finding["ordinal"]
        locations = sites[attempt, ordinal]
        text_hash = finding["text_sha256"]
        expected, causes = index.pop((attempt, lens, ordinal), (text_hash, []))
        if expected != text_hash:
            raise ValueError("stale finding digest")
        gaps = []
        if not source:
            gaps.append("missing_source")
        if not row["snapshot_matched"] or row["truncated"]:
            gaps.append("unverified_snapshot")
        if (finding["status"] != "ok" or finding["finished_at"] is None
                or finding["verdict"] not in ("pass", "fail")):
            gaps.append("incomplete_attempt")
        # A reviewer can repeat an exact citation by its unique basename.
        # Require exact coverage of every file in this observation, never a neighboring one.
        anchors = {s["path_sha256"] for s in locations if s["exact"]}
        if (finding["unresolved_reason"] or sum(s["primary"] for s in locations) != 1
                or not all(s["exact"] or (s["basename"] and s["path_sha256"] in anchors) for s in locations)):
            gaps.append("uncertain_location")
        if not causes:
            gaps.append("unmapped")
        observations.append({
            "attempt_id": attempt, "ordinal": ordinal, "ref": f"{lens}.{ordinal + 1}",
            "text_sha256": text_hash, "duplicate_of": finding["duplicate_of"],
            "severity": finding["severity"], "locations": locations,
            "causes": [] if gaps else causes, "unverified": gaps,
        })
    if index:
        raise ValueError("reference not found in this round")
    return {"source_id": source, "round_id": round_id, "identity_sha256": identity,
            "observations": observations}
