#!/usr/bin/env bash
# ReadyMap release train (2026-12-22, user: 上线之前全部应该测好，排到直接上线 / no paid test machines: 太贵了不行).
#
#   each change's gate   word check, unit tests, Go tests (precheck, before the queue), then its swap on a copy of live
#                        data with the speed budgets, without the case doubling
#   this train           started after every merge ([dev] after_merge) and hourly (readymap-train.timer); one at a time.
#                        When main is ahead of the live release, that commit is released (deploy/release.sh: the new SQL
#                        files, smoke test, watch, its own rollback). No second test: main only moves through the gate,
#                        which tested this very tree (until 2026-12-22 the train ran the whole swap again with the cases
#                        doubled, 30-40 min a release; user: 效率太低了 / 发个更新要发几个小时的).
#   at night             growth_test.sh: the doubled cases, on the live release; it alarms, it never holds a release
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
  if [ -f "$STATE/red-$SHA" ]; then say "the release of main $SHA failed before: waiting for the next merge"; exit 0; fi
  IN=$(git -C "$REPO" log --oneline --merges --first-parent "$LIVE..$SHA" | sed 's/^[0-9a-f]* //; s/^Merge //' | cut -c1-90)
  say "main $SHA is ahead of live $LIVE: release. In it:"; printf '%s\n' "$IN" | sed 's/^/  /'
  # live may have changed since the merge gate: the SQL files once more on live's objects as they are now (about 10 s), so
  # a release never stops half way through its files
  shape=$(bash "$HERE/live_shape.sh" "$REPO" "$SHA" 2>&1); rc=$?; printf '%s\n' "$shape"
  if [ $rc = 1 ]; then
    touch "$STATE/red-$SHA"
    tell action "ReadyMap: $SHA not released, its SQL does not apply on live (nothing changed)" "$(printf '%s\n' "$shape" | tail -8)"
    say "not released: $SHA's SQL does not apply on live's objects; nothing changed"; exit 1
  fi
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
