#!/usr/bin/env bash
# ReadyMap release train (2026-12-22, user: 上线之前全部应该测好，排到直接上线 / no paid test machines: 太贵了不行).
#
#   each change's gate   word check, unit tests, Go tests (precheck, before the queue), then its swap on a copy of live
#                        with the speed budgets -- without the case doubling (PAGES_SCALE=0: 12 of 30 min)
#   this train           started after every merge ([dev] after_merge) and hourly (readymap-train.timer); one at a time.
#                        When main is ahead of the live release: the full test once on main (the swap with the doubling,
#                        the growth check for every change merged since), in the machine's gate turn; green -> the
#                        release of that very commit (deploy/release.sh: the new SQL files, smoke test, watch, its own
#                        rollback). Red -> the owner is told, that commit is not tested again; the next merge tries again.
#   busy hours           release.sh refuses programs in the busy hours: the train stops and the hourly run retries.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REINS=$(cd "$HERE/../.." && pwd)
REPO=${READYMAP_REPO:-/env/code/readymap}
STATE=${REINS_HOME:-/data/system/reins}/readymap_train
mkdir -p "$STATE"
exec 9>"$STATE/lock"
flock -n 9 || { echo "train: another train runs; it takes the newest main when it is done"; exit 0; }
say() { echo "train: $(date '+%F %T') $*"; }
tell() { python3 "$HERE/notify.py" readymap-train "$1" "$2" "${3:-}" >/dev/null 2>&1 || true; }
live_sha() {   # the release live now: the newest release or rollback line of the server's log
  (cd "$REPO/qa" && timeout 120 bash deploy/release.sh --status 2>/dev/null) \
    | grep -E ' (release|rollback) ' | tail -1 | sed -nE 's/^.* rollback [^ ]+ -> ([0-9a-f]+).*$/\1/p; s/^.* release ([0-9a-f]+) \(was.*$/\1/p' | tail -1
}
for round in 1 2 3; do                      # main may move while a round runs: the next round takes it (3 at most)
  SHA=$(git -C "$REPO" rev-parse --short=7 main)
  LIVE=$(live_sha)
  [ -n "$LIVE" ] || { say "could not read the live release: stopped"; tell warn "ReadyMap train: live release unreadable"; exit 1; }
  if git -C "$REPO" merge-base --is-ancestor "$SHA" "$LIVE" 2>/dev/null; then say "main $SHA is live ($LIVE): nothing to do"; exit 0; fi
  if [ -f "$STATE/red-$SHA" ]; then say "main $SHA failed its full test before: waiting for the next merge"; exit 0; fi
  IN=$(git -C "$REPO" log --oneline --merges --first-parent "$LIVE..$SHA" | sed 's/^[0-9a-f]* //; s/^Merge //' | cut -c1-90)
  say "main $SHA is ahead of live $LIVE: full test, then release. In it:"; printf '%s\n' "$IN" | sed 's/^/  /'
  WT=$(mktemp -d /data/tmp/readymap/train-XXXX) && git -C "$REPO" worktree add -q --detach "$WT" "$SHA" || { say "no worktree"; exit 1; }
  t0=$(date +%s)
  PYTHONPATH=$REINS python3 - "$WT" "$HERE/swap_gate.sh" "$SHA" > "$STATE/test-$SHA.log" 2>&1 <<'PY'
import subprocess, sys
from reins import heavy
wt, gate, sha = sys.argv[1:4]
import os
env = {k: v for k, v in os.environ.items() if k not in ("PAGES_SCALE", "REINS_PRECHECK_PASSED")}   # the full test
with heavy.turn(f"readymap release train {sha}"):
    sys.exit(subprocess.run(["bash", gate, wt], cwd=wt, env=env).returncode)
PY
  rc=$?
  git -C "$REPO" worktree remove --force "$WT" 2>/dev/null; rm -rf "$WT"
  say "full test of $SHA: exit $rc in $(( ($(date +%s) - t0) / 60 )) min (log $STATE/test-$SHA.log)"
  if [ $rc != 0 ]; then
    touch "$STATE/red-$SHA"
    tell action "ReadyMap: main $SHA failed its full test; not released" \
      "$(grep -E 'GROWS|OVER|failing|FAIL' "$STATE/test-$SHA.log" | tail -5)
In it: $IN
Log: $STATE/test-$SHA.log"
    exit 1
  fi
  if [ "$(git -C "$REPO" rev-parse --short=7 main)" != "$SHA" ]; then say "main moved during the test: $SHA is released, the newer main goes next round"; fi
  out=$(cd "$REPO/qa" && bash deploy/release.sh "$SHA" 2>&1); rc=$?
  printf '%s\n' "$out" > "$STATE/release-$SHA.log"
  if [ $rc != 0 ]; then
    if printf '%s' "$out" | grep -q 'in the busy hours'; then say "busy hours: $SHA waits for the hourly run"; exit 0; fi
    touch "$STATE/red-$SHA"
    tell action "ReadyMap: release of $SHA failed (rolled back by itself)" "$(printf '%s\n' "$out" | tail -8)"
    say "release of $SHA failed: $(printf '%s\n' "$out" | tail -2 | tr '\n' ' ')"; exit 1
  fi
  say "released $SHA: $(printf '%s\n' "$out" | tail -1)"
  tell info "ReadyMap: $SHA released" "$IN"
done
