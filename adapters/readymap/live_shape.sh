#!/usr/bin/env bash
# live_shape.sh REPO REF: the SQL files a release of REF would apply on rmsi-db, run first on an empty database that has
# live's own objects (every table, view, function, trigger, index; no rows).
#
# Why (2026-12-22): two releases stopped half way on objects live has and the gate's weekly copy has not -- the ledger's
# triggers and views, put on rmsi-db by the ledger's own files (176 triggers, 39 functions, 18 tables that day). The copy
# proves the data and the speed; this proves the files meet what is on live today. About 10 s: a schema-only dump (the
# catalog, no table is read), restored on the test slot, then the files as deploy/release.sh runs them.
#
# Exit 0: every file applies (or there is none). 1: a file fails, its error printed. 3: live could not be asked (said; the
# merge gate goes on, the release would not get far either).
# A file that stops itself for want of rows (RAISE, SQLSTATE P0001) is said and left out: there are no rows here.
set -uo pipefail
REPO=${1:?repo} REF=${2:?ref}
HERE=$(cd "$(dirname "$0")" && pwd)
L=${READYMAP_SLOT:-/data/tmp/readymap/load400k-slot3}
WEB=${READYMAP_WEB_SSH:-rmsi-web} DB=${READYMAP_DB_SSH:-rmsi-db}
say() { echo "live shape: $*"; }
W=$(mktemp -d /tmp/live-shape-XXXXXX); N=readymap_shape_$$
bash "$HERE/test_pg.sh" "$L" || true
export LOADDB=postgres; source "$L/env.sh"; ADM=$LDSN; T=${LDSN%/*}/$N
trap 'psql "$ADM" -XAtqc "DROP DATABASE IF EXISTS $N WITH (FORCE)" >/dev/null 2>&1; rm -rf "$W"' EXIT
live=$(timeout 30 ssh -o BatchMode=yes "$WEB" 'readlink /srv/qa/app' 2>/dev/null); live=$(basename "${live:-}")
live=$(timeout 30 ssh -o BatchMode=yes "$WEB" "cat /srv/qa/releases/$live/RELEASE" 2>/dev/null | awk '{print $3}')
git -C "$REPO" cat-file -e "${live:-none}^{commit}" 2>/dev/null || { say "the live release could not be read: not checked"; exit 3; }
FILES=$(bash "$HERE/new_sql.sh" "$REPO" "$live..$REF" | grep -E '_20[0-9]{6}\.sql$')
[ -n "$FILES" ] || { say "no new SQL since live ${live:0:7}"; exit 0; }
Q() { timeout 60 ssh -o BatchMode=yes "$DB" "sudo -u postgres PGOPTIONS='-c statement_timeout=30s' $1"; }
Q "psql -X -d rmsi_automation -Atc 'SELECT file FROM readymap_gate.sql_applied'" > "$W/applied" 2>"$W/err" \
  && Q "psql -X -d rmsi_automation -Atc \"SELECT rolname FROM pg_roles WHERE rolname !~ '^pg_'\"" > "$W/roles" 2>>"$W/err" \
  && Q "pg_dump -Fc -s --lock-wait-timeout=3s -d rmsi_automation" > "$W/shape.dump" 2>>"$W/err" \
  || { say "rmsi-db could not be asked ($(tail -1 "$W/err" | cut -c1-160)): not checked"; exit 3; }
while read -r r; do
  psql "$ADM" -XAtqc "DO \$\$BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$r') THEN CREATE ROLE \"$r\" NOLOGIN; END IF; END\$\$" >/dev/null 2>&1
done < "$W/roles"
psql "$ADM" -XAtqc "CREATE DATABASE $N" || { say "no test database"; exit 1; }
pg_restore --no-owner --no-privileges -d "$T" "$W/shape.dump" > "$W/restore.log" 2>&1
e=$(grep -c '^pg_restore: error' "$W/restore.log")
[ "$e" = 0 ] || { say "live's objects did not all restore ($e errors):"; grep '^pg_restore: error' "$W/restore.log" | head -5; exit 1; }
n=0
for f in $FILES; do
  b=$(basename "$f")
  grep -qxF "$b" "$W/applied" && continue
  { echo "SET lock_timeout = '10s';"; git -C "$REPO" show "$REF:$f"; } > "$W/f.sql"
  one=-1; grep -qi concurrently "$W/f.sql" && one=
  if ! psql "$T" -X -q $one -v ON_ERROR_STOP=1 -v VERBOSITY=verbose -f "$W/f.sql" > "$W/out" 2>&1; then
    if grep -q 'ERROR:  P0001' "$W/out"; then say "$b stops itself without rows, left out: $(grep -m1 'P0001' "$W/out" | cut -c1-200)"; continue; fi
    say "$b does not apply on live's objects as they are now:"; grep -vE 'NOTICE|LOCATION' "$W/out" | tail -8; exit 1
  fi
  n=$((n + 1))
done
say "$n new SQL file(s) apply on live's objects (live ${live:0:7})"
