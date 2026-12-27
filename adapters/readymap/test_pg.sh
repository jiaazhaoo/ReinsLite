#!/usr/bin/env bash
# The test slot's own PostgreSQL (127.0.0.1:55452) is up, started here when it is not.
# 2026-12-23: the office machine restarted and nothing started it again; the nightly growth test and the weekly live
# copy failed for four days with "connection refused", and the next merge gate would have too. Now whoever needs it
# calls this first (swap_gate.sh, live_copy.sh, live_shape.sh), and readymap-test-pg.service calls it at boot.
#   test_pg.sh [SLOT]     0 = answering; 1 = could not be started (said why)
L=${1:-${READYMAP_SLOT:-/data/tmp/readymap/load400k-slot3}}
[ -f "$L/env.sh" ] && [ -x "$L/pg_up.sh" ] || { echo "test database: no slot at $L"; exit 1; }
PGB=$(sed -nE 's/^export PGB=(.*)$/\1/p' "$L/env.sh"); PGB=${PGB:-/usr/lib/postgresql/16/bin}
up() { "$PGB/pg_isready" -q -h 127.0.0.1 -p 55452 -t 3; }
up && exit 0
echo "test database: not running, starting it"
timeout 300 "$L/pg_up.sh" >/dev/null 2>&1
for _ in $(seq 1 60); do up && { echo "test database: started"; exit 0; }; sleep 2; done
echo "test database: could not be started; see $L/pglog/startup.log"
exit 1
