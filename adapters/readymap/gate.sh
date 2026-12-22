#!/usr/bin/env bash
# gate.sh CAND_WORKTREE: ReadyMap's merge gate, by tier (2026-12-17, user: 上线流程太变态了 -- a one-line page fix waited as
# long as a database migration). The tier comes from the files the candidate changes (qa/deploy/change_tier.py in the
# candidate, against main; never chosen by a person; a file no rule knows = tier 3). Checks are aimed, not fewer:
#
#   every tier  the word check, the unit tests (qa/tests, qa/review/tests, qa/inbox/tests)
#   tier 1      pages only: each changed page opened in headless Chromium, main's version and the candidate's, on a review
#               server of this run's own copy of the test database; a script error main's page does not have = red.
#               No Go tests (no Go changed: main's passed).
#   tier 2      programs: Go vet + tests; the release swap on a copy of the test database (swap_gate.sh), every person's
#               reads compared old vs new -- skipped when the review server's program does not change (nothing to
#               swap; the release does not swap it either)
#   tier 3      the database: Go vet + tests; the full swap on a fresh copy of the kept test database with the
#               candidate's new SQL applied while main's server runs on it; every read compared
#
# The per-person compare is evidence here only: the copy is frozen (nobody writes to it), so any difference comes from
# the code. The live release does not compare (user 2026-12-17); it keeps the old server running and watches the new.
#
# Gates run side by side: each swap has its own database copy and ports (swap_gate.sh). A candidate without
# change_tier.py (branched before it existed) is tier 3.
set -uo pipefail
# run from a private copy: a merge that rewrites this file while a gate runs must not change the running gate (bash
# reads a script as it goes; 2026-12-17 a gate died on "e: command not found" after its file was rewritten)
if [ -z "${GATE_SH_SELF:-}" ]; then
  c=$(mktemp /tmp/readymap-gate-XXXXXX.sh); cp "$0" "$c"
  GATE_SH_HERE=$(cd "$(dirname "$0")" && pwd) GATE_SH_SELF=$c exec bash "$c" "$@"
fi
trap 'rm -f "$GATE_SH_SELF"' EXIT
CAND=${1:?candidate worktree}
HERE=$GATE_SH_HERE
cd "$CAND" || exit 1
# the case doubling (12 of 30 min) runs at night on the live release (growth_test.sh, 2026-12-22): each change's gate measures the pages against their budgets without it
export PAGES_SCALE=${PAGES_SCALE:-0}
t0=$(date +%s)
step() { echo "gate: $1 ($(( $(date +%s) - t0 )) s)"; }
python3 /env/code/standards/vocab/check.py diff || exit 1
if [ -f qa/deploy/change_tier.py ]; then
  python3 qa/deploy/change_tier.py --base main --ref HEAD --json > /tmp/gate-tier-$$.json || { echo "gate: change_tier.py failed"; exit 1; }
else
  echo '{"tier": 3, "files": [], "review_changes": true, "review_page": true, "shadow_reads": "", "shadow_all": true}' > /tmp/gate-tier-$$.json
fi
tj() { python3 -c "import json; v=json.load(open('/tmp/gate-tier-$$.json'))['$1']; print(str(v).lower() if isinstance(v,bool) else (' '.join(v) if isinstance(v,list) else v))"; }
TIER=$(tj tier); REVIEW_CHANGES=$(tj review_changes)
FILES=$(python3 -c "import json; print(' '.join(f['file'] for f in json.load(open('/tmp/gate-tier-$$.json'))['files']))")
rm -f /tmp/gate-tier-$$.json
[ "$TIER" -ge 1 ] || TIER=1
[ -f qa/deploy/change_tier.py ] && python3 qa/deploy/change_tier.py --base main --ref HEAD | sed 's/^/gate: /'
echo "gate: tier $TIER"
if [ "${REINS_PRECHECK_PASSED:-}" = 1 ] && [ -z "${GATE_FAST_ONLY:-}" ]; then
  step "word check, unit tests and Go tests passed in the precheck"
else
# a test that fails is named, and its whole output kept (2026-12-22: one failure showed only "failures=1", passed on every
# later run, and could not be traced)
KEEP=${REINS_HOME:-/data/system/reins}/logs/readymap-gate-tests; mkdir -p "$KEEP" 2>/dev/null || KEEP=/tmp
tests() {   # tests NAME LINES CMD...: the command's last LINES; failing: which tests, and where the output is
  local name=$1 n=$2 out rc; shift 2; out=$(mktemp)
  "$@" > "$out" 2>&1; rc=$?; tail -"$n" "$out"
  if [ $rc != 0 ]; then
    local kept="$KEEP/$(date +%Y%m%dT%H%M%S)-$name.log"; cp "$out" "$kept"
    grep -E "^(FAIL|ERROR|FAILED)[: ]" "$out" | head -10; echo "gate: $name tests failed; whole output: $kept"
  fi
  rm -f "$out"; return $rc
}
tests unit 3 python3 -m unittest discover -s qa/tests -q || exit 1
tests review 2 python3 -m pytest -q qa/review/tests || exit 1
if [ -d qa/inbox/tests ]; then tests inbox 1 python3 -m pytest -q qa/inbox/tests || exit 1; fi
step "unit tests passed"
if [ "$TIER" -ge 2 ] && [ -d qa/go ]; then
  (cd qa/go && go vet ./... && go test ./... > /tmp/gate-go-$$.txt 2>&1) || { grep -v "^ok\|no test files" /tmp/gate-go-$$.txt | head -20; rm -f /tmp/gate-go-$$.txt; echo "gate: Go tests failed"; exit 1; }
  rm -f /tmp/gate-go-$$.txt; step "Go vet + tests passed"
fi
fi
[ -n "${GATE_FAST_ONLY:-}" ] && { step "precheck passed"; exit 0; }
case $TIER in
  1)
    PAGES=$(for f in $FILES; do case $f in qa/review/*.html|qa/gate/static/*) echo "$f";; esac; done | tr '\n' ' ')
    if [ -z "${PAGES// }" ]; then step "no page changed (docs / tests only): nothing to open"; exit 0; fi
    SWAP_GATE_PAGE=1 SWAP_GATE_PAGE_CMD="python3 $HERE/page_gate.py $CAND $PAGES" bash "$HERE/swap_gate.sh" "$CAND" || { echo "gate: page check failed"; exit 1; }
    step "page check passed" ;;
  2)
    if [ "$REVIEW_CHANGES" != true ]; then
      step "the review server's program does not change: no swap to try (the release does not swap it)"; exit 0
    fi
    bash "$HERE/swap_gate.sh" "$CAND" || exit 1
    step "swap passed" ;;
  *)
    SQL=$(bash "$HERE/new_sql.sh" . main..HEAD | tr '\n' ' ') || { echo "gate: the new SQL files could not be listed"; exit 1; }
    if [ -n "${SQL// }" ]; then      # the files meet live's own objects first (about 10 s; 2026-12-22: two releases stopped there)
      bash "$HERE/live_shape.sh" . HEAD; [ $? != 1 ] || { echo "gate: the new SQL does not apply on live's objects"; exit 1; }
      step "live's objects checked"
    fi
    SWAP_GATE_SQL="$SQL" SWAP_GATE_READS= bash "$HERE/swap_gate.sh" "$CAND" || exit 1
    step "full swap passed${SQL:+ with $SQL}" ;;
esac
