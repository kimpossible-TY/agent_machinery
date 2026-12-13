"""Prioritize EGM codebase checks using short evidence excerpts from a single Git SHA."""
import time

from . import semantic

ALIGNMENT = {
    "contradicted": "The implementation visibly conflicts with a specific documented claim.",
    "test_gap": "Implementation supports the claim, but the supplied tests do not exercise that behavior.",
    "supported": "Both implementation and test assertions directly support the claim.",
    "insufficient": "The snippets are irrelevant, ambiguous or too short to judge the claim.",
}
PRIORITY = ("contradicted", "test_gap", "insufficient", "uncertain", "not_evaluated", "supported")
RELEVANCE = {
    "direct": "The snippet implements or directly tests the documented behavior, even if it disagrees.",
    "related": "Related helper or partial evidence, without the decisive behavior.",
    "mention": "Only a name, comment, import or otherwise unrelated match.",
    "unclear": "Too little context to decide.",
}
FILE_PRIORITY = ("direct", "related", "unclear", "uncertain", "mention")


def _snippets(search, candidate, cache):
    # Enrich literal grep matches with a few nearby lines, without using the
    # working copy or trusting caller-supplied paths outside the tracked set.
    path = candidate["path"]
    if path not in cache and path in search.files:
        cache[path] = []
        try:
            size = int(search._git("cat-file", "-s", f"{search.revision}:{path}"))
            if size <= 512 * 1024:
                cache[path] = search.document_lines(path)
        except (TimeoutError, ValueError):
            pass
    lines = cache.get(path, [])
    visible = {match["line"]: match["text"] for match in candidate["matches"]}
    for match in candidate["matches"]:
        for i in range(max(1, match["line"] - 1), min(len(lines), match["line"] + 4) + 1):
            if len(visible) >= 8:
                break
            if lines[i - 1].strip():
                visible.setdefault(i, lines[i - 1][:240])
    return [visible[i] for i in sorted(visible)]


def prioritize(search, candidates, config, *, live=False, decision_file=None, live_cache=None):
    """Classify evidence groups. Even a high score cannot establish verification."""
    inputs, questions, cache, file_keys = {}, {}, {}, {}
    previous_deadline = search.deadline
    search.deadline = time.monotonic() + 3
    try:
        for i, hit in enumerate(candidates):
            if hit["revision"] != search.revision:
                raise ValueError("EGM revision mismatch")
            if not hit["implementation"] and not hit["tests"]:
                continue
            inputs[f"claim_{i}"] = {
                "claim": hit["requirement"]["text"],
                **{kind: [_snippets(search, candidate, cache) for candidate in hit[kind]]
                   for kind in ("implementation", "tests")},
            }
            questions[f"egm_{i}"] = semantic.question(
                f"Compare only claim_{i} to its supplied implementation and tests. "
                "A shared identifier does not establish behavior. A missing snippet does not "
                "establish absence in the repository. Choose insufficient if the code is inconclusive.",
                ALIGNMENT)
        # Explicit --line searches can return many files. Keep the original
        # lexical order as evidence and separately rank these matches.
        if len(candidates) == 1:
            for kind in ("implementation", "tests"):
                files = candidates[0][kind]
                if len(files) > 1:
                    for index in range(len(files)):
                        key = f"egm_{len(questions)}"
                        file_keys[kind, index] = key
                        questions[key] = semantic.question(
                            f"How directly does zero-based claim_0.{kind}[{index}] address claim_0.claim? "
                            "Evaluate this snippet alone, independently of other matches.", RELEVANCE)
    finally:
        search.deadline = previous_deadline
    meta, answers = semantic.assess(
        config, inputs, questions, binding={"revision": search.revision, "candidates": candidates},
        live=live, decision_file=decision_file, live_cache=live_cache,
    )
    rows = []
    for i, hit in enumerate(candidates):
        answer = answers.get(f"egm_{i}", {})
        claim = hit["requirement"]
        alignment = answer.get("choice", "not_evaluated")
        if alignment == "supported" and (not hit["implementation"] or not hit["tests"]):
            alignment = "insufficient"
        if alignment in ("test_gap", "contradicted") and not hit["implementation"]:
            alignment = "insufficient"
        rows.append({
            "candidate_index": i, "document": claim["document"], "line": claim["line"],
            "alignment": alignment, "confidence": answer.get("confidence"),
            **{kind: [{"path": file["path"], "lines": [match["line"] for match in file["matches"]]}
                      for file in hit[kind]] for kind in ("implementation", "tests")},
        })
    rows.sort(key=lambda row: PRIORITY.index(row["alignment"]))
    if answers and file_keys:
        for (kind, index), key in file_keys.items():
            answer = answers[key]
            rows[0][kind][index].update(relevance=answer["choice"], confidence=answer["confidence"])
        for kind in ("implementation", "tests"):
            if len(rows[0][kind]) > 1:
                rows[0][kind].sort(key=lambda file: FILE_PRIORITY.index(file["relevance"]))
    return {**meta, "revision": search.revision, "review_order": rows}
