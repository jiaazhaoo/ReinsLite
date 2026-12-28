#!/usr/bin/env bash
# Does ReadyMap get slower as the cases grow? (2026-12-22, taken out of the release train: 30-40 min before every release)
# At night (readymap-growth.timer), on the release that is live: the swap on a copy of live data with every case doubled
# and each page's reads counted before and after (qa/tests/leader/pages.py). Red -> the owner is told; nothing is held
# or rolled back. A release already tested green is not tested again.
# Then, on the same copy with its cases doubled (after_checks.sh, each check of that release): the map layer's drawings
# are compared with the database (qa/tests/leader/db_polygons_check.py) and 200 reviewers work at once for 5 minutes
# (qa/tests/leader/crowd.py): a difference, a request that fails or one that makes people wait over its limit is red too.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REINS=$(cd "$HERE/../.." && pwd)
REPO=${READYMAP_REPO:-/env/code/readymap}
STATE=${REINS_HOME:-/data/system/reins}/readymap_train
mkdir -p "$STATE"
exec 9>"$STATE/growth.lock"
flock -n 9 || { echo "growth: another run is on"; exit 0; }
SHA=$(cd "$REPO/qa" && timeout 120 bash deploy/release.sh --status 2>/dev/null | grep -E ' (release|rollback) ' | tail -1 \
  | sed -nE 's/^.* rollback [^ ]+ -> ([0-9a-f]+).*$/\1/p; s/^.* release ([0-9a-f]+) \(was.*$/\1/p' | tail -1)
[ -n "$SHA" ] || { echo "growth: could not read the live release"; exit 1; }
[ ! -f "$STATE/growth-green-$SHA" ] || { echo "growth: $SHA passed before"; exit 0; }
LOG=$STATE/growth-$SHA.log
WT=$(mktemp -d /data/tmp/readymap/growth-XXXX) && git -C "$REPO" worktree add -q --detach "$WT" "$SHA" || { echo "growth: no worktree"; exit 1; }
t0=$(date +%s)
PYTHONPATH=$REINS python3 - "$WT" "$HERE/swap_gate.sh" "$SHA" > "$LOG" 2>&1 <<'PY'
import os, subprocess, sys
from reins import heavy
wt, gate, sha = sys.argv[1:4]
env = {k: v for k, v in os.environ.items() if k not in ("PAGES_SCALE", "REINS_PRECHECK_PASSED")}   # with the doubling
# after the doubling, on the same copy: the release's own checks, each if it has it (after_checks.sh: the map layer's
# drawings against the database, then 200 reviewers at once; 2026-12-27/28)
env["SWAP_GATE_AFTER"] = "bash " + os.path.join(os.path.dirname(os.path.abspath(gate)), "after_checks.sh") + " " + wt
with heavy.turn(f"readymap growth test {sha}"):
    sys.exit(subprocess.run(["bash", gate, wt], cwd=wt, env=env).returncode)
PY
rc=$?
git -C "$REPO" worktree remove --force "$WT" 2>/dev/null; rm -rf "$WT"
echo "growth: $SHA exit $rc in $(( ($(date +%s) - t0) / 60 )) min (log $LOG)"
if [ $rc = 0 ]; then touch "$STATE/growth-green-$SHA"; exit 0; fi
python3 "$HERE/notify.py" readymap-growth warn "ReadyMap $SHA: the night test failed (slower as the cases grow, or slow with 200 reviewers)" \
  "$(grep -E 'GROWS|OVER|failing|FAIL' "$LOG" | tail -5 | grep . || tail -5 "$LOG")
Nothing was held or rolled back. Log: $LOG" >/dev/null 2>&1 || true
exit 1
