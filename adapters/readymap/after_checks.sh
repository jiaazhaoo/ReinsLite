#!/usr/bin/env bash
# after_checks.sh WORKTREE --review URL --dsn DSN: the checks the night test runs on the swap gate's copy after the swap
# (swap_gate.sh SWAP_GATE_AFTER), one after the other, each only if the release has it:
#   qa/tests/leader/db_polygons_check.py   the map layer's drawings against the database (it writes a few events)
#   qa/tests/leader/crowd.py               200 reviewers at once
# All are run; exit 1 if any failed.
set -uo pipefail
WT=${1:?worktree}; shift
rc=0
for c in db_polygons_check.py crowd.py; do
  f="$WT/qa/tests/leader/$c"
  [ -f "$f" ] || continue
  python3 "$f" "$@" || rc=1
done
exit $rc
