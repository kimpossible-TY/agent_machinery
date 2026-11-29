#!/bin/sh
# Run manually. Historical checks operate only on an independent local clone.
set -eu
case "$#:${1:-}" in
    0:) keep=0 ;;
    1:--keep) keep=1 ;;
    *) echo "Usage: $0 [--keep]" >&2; exit 2 ;;
esac
gates=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/omb-replay.XXXXXX")
cleanup() {
    if [ "$keep" = 0 ]; then
        rm -r -- "$tmp"
    fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
echo "Replay directory: $tmp"
git clone --quiet --local --no-hardlinks --no-checkout "$HOME/Developer/lagrangian" "$tmp/lagrangian"
cd "$tmp/lagrangian"
py=/opt/homebrew/bin/python3
for sha in e20d008c f67c3218; do
    git switch --quiet --detach "$sha"
    if "$py" -B "$gates/check-delivery.py" --base "HEAD^1" >"$tmp/$sha.log" 2>&1; then
        echo "$sha: unexpected pass" >&2
        exit 1
    fi
    cat "$tmp/$sha.log"
    grep -Ei 'unregistered|owner correction|owner source drift|integrated owner source drift' "$tmp/$sha.log" >/dev/null
done
git switch --quiet --detach 9c57fb6
# Representative assertions derived from PR #44's scope and the residual source.
cat > "$tmp/pr40.json" <<'JSON'
{"findings":[
  {"id":"S1","status":"open","command":"require-match","path":"openspec/changes/optimize-tailnet-viewer-transport/specs/responsive-reader/spec.md","pattern":"contentHash"},
  {"id":"S3","status":"open","command":"forbid-match","path":"tools/flow-reader/flow_reader/server/preview_proxy.py","pattern":"handler\\.send_header\\(\"Cache-Control\", \"no-store\"\\)"},
  {"id":"S4","status":"open","command":"forbid-match","path":"tools/flow-reader/flow_reader/server/http.py","pattern":"inspect\\.signature\\(compiler_pool\\.poll\\)"}
]}
JSON
if "$py" -B "$gates/check-findings.py" --ledger "$tmp/pr40.json" >"$tmp/findings.log" 2>&1; then
    echo 'unexpected findings pass' >&2
    exit 1
fi
cat "$tmp/findings.log"
for id in S1 S3 S4; do grep "^$id:" "$tmp/findings.log" >/dev/null; done
if "$py" -B "$gates/check-task-evidence.py" --base "HEAD^1" openspec/changes/optimize-tailnet-viewer-transport/tasks.md >"$tmp/tasks.log" 2>&1; then
    echo 'unexpected tasks pass' >&2
    exit 1
fi
grep -F -- '- [x] 2.3' "$tmp/tasks.log"
