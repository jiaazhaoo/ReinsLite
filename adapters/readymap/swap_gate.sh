#!/usr/bin/env bash
# swap_gate.sh CAND_WORKTREE: ReadyMap's real release swap on the test slot, as part of the merge gate (2026-12-16:
# two releases failed on live in the swap -- a readiness check the new review server could not pass, then a crash in
# every reviewer's own list -- and neither was seen before the release).
#
# main's review program is swapped up as the live one; the candidate's admin then does exactly what the live release
# does (`admin swap -home H`, review servers started by $QA_REVIEW_CTL): build the view, start the candidate's review
# server on the other port, wait for it to be ready, compare it with main's for every reviewer and leader (the swap's
# compare), and switch. Exit 0 only when the swap switched.
#
# Since 2026-12-17 (user: 上线流程太变态了) each run has its own copy of the kept test database and its own two ports,
# so gates run side by side (no lock held for the whole run; only the copy is made under the slot's lock, ~1 s):
#   - the kept database (readymap_load40k, the "template") follows main: the forward SQL files main added since its mark
#     (public.gate_template) are applied to it first, under the lock, so a copy always starts where live is;
#   - SWAP_GATE_SQL="FILE ..." (tier 3: the candidate's own new SQL, repo paths) are applied to the copy after main's
#     server is up and before the candidate's swap -- the order of a live release;
#   - SWAP_GATE_READS: the compare's reads (QA_SWAP_SHADOW_READS; empty = all of them);
#   - SWAP_GATE_PAGE=1: no candidate swap -- the candidate's pages beside main's programs; the review server stays up and
#     its port is written to $SWAP_GATE_PAGE_OUT for the page check (adapters/readymap/page_gate.py), which runs inside.
# No slot on this machine: skipped (exit 0, said so).
set -uo pipefail
# run from a private copy: a merge that rewrites this file while a gate runs must not change the running gate (bash
# reads a script as it goes; 2026-12-17 a gate died on "e: command not found" after its file was rewritten)
if [ -z "${SWAP_GATE_SELF:-}" ]; then
  c=$(mktemp /tmp/readymap-swapgate-XXXXXX.sh); cp "$0" "$c"
  SWAP_GATE_HERE=$(cd "$(dirname "$0")" && pwd) SWAP_GATE_SELF=$c exec bash "$c" "$@"
fi
trap 'rm -f "$SWAP_GATE_SELF"' EXIT
CAND=${1:?candidate worktree}
L=${READYMAP_SLOT:-/data/tmp/readymap/load400k-slot3}
T0=$(date +%s); took() { local n=$(date +%s); echo "swap gate: $1 in $(( n - T0 )) s"; T0=$n; }   # where the time goes
MAIN_REPO=${READYMAP_REPO:-/env/code/readymap}
[ -d "$L" ] && [ -f "$L/env.sh" ] || { echo "swap gate: no test slot at $L: skipped"; exit 0; }
bash "$SWAP_GATE_HERE/test_pg.sh" "$L" || { echo "swap gate: FAILED: the test database is down"; exit 1; }
# the kept database: the weekly copy of live data when it is in (live_copy.sh, readymap_live_tpl) and the disk has room
# for a copy of it, else the synthetic 40k; said in the gate's output either way
export LOADDB=postgres; source "$L/env.sh"
TEMPLATE=${SWAP_GATE_TEMPLATE:-}
if [ -z "$TEMPLATE" ]; then
  lsz=$(psql "$LDSN" -XAtqc "SELECT pg_database_size('readymap_live_tpl') / 1073741824" 2>/dev/null)
  free=$(df -BG --output=avail /var/tmp | tail -1 | tr -dc 0-9)
  if [ -n "$lsz" ] && [ "${free:-0}" -ge $(( lsz + 20 )) ]; then TEMPLATE=readymap_live_tpl
  else TEMPLATE=readymap_load40k; [ -z "$lsz" ] || echo "swap gate: ${free} GB free, the live copy needs $(( lsz + 20 )): the synthetic 40k instead"; fi
fi
echo "swap gate: kept database $TEMPLATE$(psql "${LDSN%/*}/$TEMPLATE" -XAtqc "SELECT ' (' || why || ')' FROM public.gate_template ORDER BY at LIMIT 1" 2>/dev/null)"
# how old the live copy is: older than 8 days means a weekly copy was missed (2026-12-21: a week on the 12-13 copy)
stamp=$(psql "${LDSN%/*}/$TEMPLATE" -XAtqc "SELECT why FROM public.gate_template ORDER BY at LIMIT 1" 2>/dev/null | grep -oE '[0-9]{8}-[0-9]{4}')
if [ -n "$stamp" ]; then
  age=$(( ( $(date +%s) - $(date -d "${stamp:0:8} ${stamp:9:2}:${stamp:11:2} UTC" +%s) ) / 86400 ))
  if [ "$age" -gt 8 ]; then
    echo "swap gate: the live copy is $age days old (a weekly copy was missed): run adapters/readymap/live_copy.sh"
    python3 "$(dirname "$0")/notify.py" readymap-live-copy warn "ReadyMap gate: live copy $age days old" \
      "The merge gate tests on the backup of $stamp; run adapters/readymap/live_copy.sh" >/dev/null 2>&1 || true
  fi
fi
HERE=$SWAP_GATE_HERE
avail=$(free -g | awk '/^Mem:/{print $7}'); [ "${avail:-0}" -ge 6 ] || { echo "swap gate: only ${avail} GB of memory free (6 needed): not started"; exit 1; }
export LOADDB=$TEMPLATE; source "$L/env.sh"
ADM="${LDSN%/*}/postgres"
COPY="readymap_gate_$$_$(date +%s)"
CS="qa/deploy/case_state_live_20261211.sh qa/deploy/case_state_now_20261211.sql qa/deploy/case_state_now_indexes_20261211.sql"   # the case state files
BASE=$(git -C "$MAIN_REPO" rev-parse --short main); BASE_FULL=$(git -C "$MAIN_REPO" rev-parse main)
NEWR=$(git -C "$CAND" rev-parse --short HEAD); [ "$BASE" != "$NEWR" ] || NEWR="$NEWR-c"
forward() {   # forward SQL files (no undo / rollback / unswitch), oldest first by the commit that added them
  bash "$HERE/new_sql.sh" "$1" "$2"
}
# the kept database follows main, then this run's copy is made: both under the slot's lock (seconds)
(
  flock -w 1800 9 || { echo "swap gate: the slot's lock was not free within 30 min"; exit 1; }
  psql "$LDSN" -XAtq -c "CREATE TABLE IF NOT EXISTS public.gate_template (main_sha text NOT NULL, at timestamptz NOT NULL DEFAULT now(), why text)" || exit 1
  psql "$LDSN" -XAtq -c "CREATE TABLE IF NOT EXISTS public.gate_template_file (file text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now())" \
    -c "ALTER TABLE public.gate_template_file ADD COLUMN IF NOT EXISTS note text" || exit 1
  mark=$(psql "$LDSN" -XAtq -c "SELECT main_sha FROM public.gate_template ORDER BY at DESC LIMIT 1")
  if [ -z "$mark" ] || ! git -C "$MAIN_REPO" cat-file -e "$mark^{commit}" 2>/dev/null; then
    psql "$LDSN" -XAtq -c "INSERT INTO public.gate_template (main_sha, why) VALUES ('$BASE_FULL', 'first mark: the kept database taken as main')" || exit 1
  elif [ "$mark" != "$BASE_FULL" ]; then
    # review_views.sql first when main changed it: a live tier-3 release applies it (idempotent) before anything reads
    # it, and a new file may read what it adds (2026-12-22: verdict_label, every tier-3 gate failed until applied by hand)
    if [ -n "$(git -C "$MAIN_REPO" diff --name-only "$mark" "$BASE_FULL" -- qa/deploy/review_views.sql)" ]; then
      git -C "$MAIN_REPO" show "main:qa/deploy/review_views.sql" | psql "$LDSN" -X -q -v ON_ERROR_STOP=1 > /tmp/swapgate-rv-$$.txt 2>&1 || {
        echo "swap gate: main's qa/deploy/review_views.sql does not apply on the kept test database $TEMPLATE:"; tail -5 /tmp/swapgate-rv-$$.txt
        rm -f /tmp/swapgate-rv-$$.txt; exit 1; }
      rm -f /tmp/swapgate-rv-$$.txt
      echo "swap gate: main's qa/deploy/review_views.sql applied to the kept test database (changed since its mark)"
    fi
    for f in $(forward "$MAIN_REPO" "$mark..$BASE_FULL"); do
      git -C "$MAIN_REPO" cat-file -e "main:$f" 2>/dev/null || continue
      # a file already rolled on (a run that stopped at a later file) is not run twice: not every file can be
      [ -n "$(psql "$LDSN" -XAtq -c "SELECT 1 FROM public.gate_template_file WHERE file = '$f'")" ] && continue
      # roles the file grants to or gives ownership to exist on live, not in this cluster: made here, without login
      # (only GRANT ... TO, REVOKE ... FROM, OWNER TO: a query's 'tableowner FROM pg_tables WHERE' made a role
      # pg_tablesWHEREschemaname, refused, and stopped every merge -- worklist_done_20261217.sql, 2026-12-17)
      for r in $(git -C "$MAIN_REPO" show "main:$f" | grep -oiE '(\bGRANT\b[^;]*[[:space:]]TO|\bREVOKE\b[^;]*[[:space:]]FROM|\bOWNER[[:space:]]+TO)[[:space:]]+[a-z_][a-z0-9_]*([[:space:]]*,[[:space:]]*[a-z_][a-z0-9_]*)*' \
                 | sed -E 's/.*[[:space:]](TO|FROM)[[:space:]]+//I' | tr ',' '\n' | tr -d ' ' | grep -viE '^(public|current_user|session_user)?$' | sort -u); do
        psql "$LDSN" -XAtq -c "DO \$\$BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$r') THEN CREATE ROLE $r NOLOGIN; END IF; END\$\$" || exit 1
      done
      # one transaction, as a failed file must leave the kept database as it was; a file that commits by itself
      # (COMMIT inside a DO block) or cannot run in one (CREATE INDEX CONCURRENTLY, VACUUM) is run as live runs it
      one=-1; git -C "$MAIN_REPO" show "main:$f" | grep -qiE '^[[:space:]]*(COMMIT[[:space:]]*;|VACUUM)|CONCURRENTLY' && one=
      git -C "$MAIN_REPO" show "main:$f" | psql "$LDSN" -X -q $one -v ON_ERROR_STOP=1 -v VERBOSITY=verbose > /tmp/swapgate-tpl-$$.txt 2>&1 || {
        # the live copy is up to a week old: a data-only file that checks for live rows newer than the copy stops
        # itself (RAISE, SQLSTATE P0001) in its one transaction, so nothing changed -- left out, said, and recorded
        if [ "$TEMPLATE" != readymap_load40k ] && [ -n "$one" ] && grep -q 'ERROR:  P0001' /tmp/swapgate-tpl-$$.txt; then
          why=$(grep -m1 'ERROR:  P0001' /tmp/swapgate-tpl-$$.txt | sed 's/.*P0001: //; s/'"'"'/'"''"'/g')
          psql "$LDSN" -XAtq -c "INSERT INTO public.gate_template_file (file, note) VALUES ('$f', 'left out: $why') ON CONFLICT DO NOTHING" || exit 1
          echo "swap gate: main's $f left out on the live copy (it checks for live rows newer than the copy): $why"
          continue
        fi
        echo "swap gate: main's $f does not apply on the kept test database $TEMPLATE:"; tail -5 /tmp/swapgate-tpl-$$.txt
        echo "Put it right by hand on $TEMPLATE, then: INSERT INTO public.gate_template (main_sha, why) VALUES ('$BASE_FULL', '...')"
        rm -f /tmp/swapgate-tpl-$$.txt; exit 1; }
      psql "$LDSN" -XAtq -c "INSERT INTO public.gate_template_file (file) VALUES ('$f') ON CONFLICT DO NOTHING" || exit 1
      echo "swap gate: main's $f applied to the kept test database"
    done
    rm -f /tmp/swapgate-tpl-$$.txt
    psql "$LDSN" -XAtq -c "INSERT INTO public.gate_template (main_sha, why) VALUES ('$BASE_FULL', 'rolled forward by a gate')" -c "TRUNCATE public.gate_template_file" || exit 1
  fi
  # the case state main's live script works out, once on the kept database (minutes on the live copy), not on every copy
  csv=$(git -C "$MAIN_REPO" rev-parse $(for f in $CS; do echo "main:$f"; done) 2>/dev/null | sha1sum | cut -c1-12)
  psql "$LDSN" -XAtq -c "CREATE TABLE IF NOT EXISTS public.gate_template_case_state (version text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now())" || exit 1
  if [ -z "$(psql "$LDSN" -XAtq -c "SELECT 1 FROM public.gate_template_case_state WHERE version = '$csv'")" ]; then
    M=$(mktemp -d "$L/swapgate-cs-XXXX"); git -C "$MAIN_REPO" archive main qa/deploy | tar -x -C "$M"
    PGUSER=load PGPASSWORD=$(cat "$L/.pgpw") bash "$M/qa/deploy/case_state_live_20261211.sh" --apply --local 55452 "$TEMPLATE" --max-io 60 > "$M.txt" 2>&1 \
      || { echo "swap gate: main's case state script failed on the kept database $TEMPLATE:"; tail -5 "$M.txt"; rm -rf "$M" "$M.txt"; exit 1; }
    rm -rf "$M" "$M.txt"
    psql "$LDSN" -XAtq -c "INSERT INTO public.gate_template_case_state (version) VALUES ('$csv')" || exit 1
    took "case state of main worked out once on the kept database $TEMPLATE"
  fi
  for i in $(seq 1 60); do
    psql "$ADM" -XAtq -c "CREATE DATABASE $COPY TEMPLATE $TEMPLATE STRATEGY FILE_COPY" 2>/dev/null && { took "test database $COPY copied from $TEMPLATE"; exit 0; }
    sleep 5   # someone is connected to the kept database: a copy needs it idle
  done
  echo "swap gate: could not copy $TEMPLATE (in use for 5 min)"; exit 1
) 9>>"$L/.gate.lock" || exit 1
T0=$(date +%s)
export LOADDB=$COPY; source "$L/env.sh"
# two free ports of our own
port_free() { ! ss -Hltn "sport = :$1" 2>/dev/null | grep -q .; }
for i in $(seq 1 50); do P1=$(( 18200 + 2 * (RANDOM % 300) )); P2=$((P1 + 1)); port_free $P1 && port_free $P2 && break; done
H=$(mktemp -d "$L/swapgate-XXXX")
cleanup() {
  rm -f "$SWAP_GATE_SELF"
  [ -n "${SWAP_GATE_KEEP:-}" ] && { cp "$H"/*.json "$H"/swap.err /tmp/ 2>/dev/null; }
  [ -x "$H/ctl.sh" ] && { "$H/ctl.sh" stop $P1; "$H/ctl.sh" stop $P2; }
  rm -rf "$H"
  psql "$ADM" -XAtq -c "DROP DATABASE IF EXISTS $COPY WITH (FORCE)" >/dev/null 2>&1
}
trap cleanup EXIT
mkdir -p "$H/review" "$H/secrets" "$H/views"; cp -r "$L/home/secrets/." "$H/secrets/"
release() {   # release SRC_DIR NAME: the review page files and the review + admin programs, as release.sh lays them out
  local src=$1 name=$2 r=$H/releases/$2
  mkdir -p "$r/bin" "$r/review"
  git -C "$src" archive HEAD qa/review | tar -x -C "$r" --strip-components=1
  (cd "$src/qa/go" && go build -o "$r/bin/" ./cmd/review ./cmd/admin) || { echo "swap gate: build of $name failed"; exit 1; }
}
B=$(mktemp -d "$L/swapgate-main-XXXX"); git -C "$MAIN_REPO" worktree add -q --detach "$B" main
release "$B" "$BASE"; git -C "$MAIN_REPO" worktree remove --force "$B"
release "$CAND" "$NEWR"
took "main and the candidate built"
# the case state the candidate expects (its live script, on this run's copy)
# (already on the kept database as main has it; run again here only when the candidate changes it)
if ! git -C "$CAND" diff --quiet main -- $CS; then
  PGUSER=load PGPASSWORD=$(cat "$L/.pgpw") bash "$CAND/qa/deploy/case_state_live_20261211.sh" --apply --local 55452 "$LOADDB" --max-io 60 > "$H/live.txt" 2>&1 \
    || { echo "swap gate: the case state script failed:"; tail -5 "$H/live.txt"; exit 1; }
  took "the candidate's case state worked out on the copy"
fi
cat > "$H/ctl.sh" <<CTL
#!/usr/bin/env bash
# review server control as qa-review@PORT: start/restart/stop the program of the release app points at now
a=\$1; p=\$2; pf=$H/review-\$p.pid
[ -s \$pf ] && kill \$(cat \$pf) 2>/dev/null && sleep 2; rm -f \$pf
[ \$a = stop ] && exit 0
r=\$(readlink -f $H/app)
# no OS key (OS_KEY_FILE too: without it the server reads the office key file and fetched real OS map tiles over the
# internet, 100-360 ms each, which held the browser's connections and slowed the leader filter test; 2026-12-21)
QA_GEOS_LIB=/usr/lib/x86_64-linux-gnu/libgeos_c.so.1 QA_STORE=pg QA_SQL_DSN="$LDSN" BASEMAP_DSN="$LDSN" MALLOC_ARENA_MAX=2 \
  OS_WINDOW_API_URL= OS_API_KEY= OS_KEY_FILE=/dev/null GOMEMLIMIT=2GiB CASE_PREFIX= TILE_DIR=$L/tiles \
  setsid \$r/bin/review -listen 127.0.0.1:\$p -eval $H/view-\$p -review-dir $H/review -db $H/review/review.db -case \
  -geos /usr/lib/x86_64-linux-gnu/libgeos_c.so.1 \${SWAP_GATE_INDEX:+-index \$SWAP_GATE_INDEX} > $H/review-\$p.log 2>&1 < /dev/null & echo \$! > \$pf
CTL
chmod +x "$H/ctl.sh"
admin() {   # admin REL ARGS...: that release's admin, as on the live server
  local rel=$1; shift
  QA_REVIEW_CTL=$H/ctl.sh QA_REVIEW_PORTS=$P1,$P2 QA_STORE=pg QA_HOME=$H QA_SQL_DSN="$LDSN" "$H/releases/$rel/bin/admin" "$@"
}
# the speed budgets (user 2026-12-17, binding: filter keys 0.3 s per 20,000, own list 0.3 s per 5,000, a case 0.2 s): the
# candidate's own check against its review server on this run's copy; over budget fails the merge. A candidate without
# the check (branched before it) skips it.
budget() {   # budget PORT
  [ -f "$CAND/qa/tests/leader/budget.py" ] || return 0
  python3 "$CAND/qa/tests/leader/budget.py" --review "http://127.0.0.1:$1" --dsn "$LDSN" 2>&1 | sed 's/^/swap gate: budget: /'
  return ${PIPESTATUS[0]}
}
# tier 1: the candidate's pages beside main's programs (the very same Go: no program changed); the page check runs here
if [ -n "${SWAP_GATE_PAGE:-}" ]; then
  export SWAP_GATE_INDEX=$H/page.html; cp "$H/releases/$NEWR/review/index.html" "$SWAP_GATE_INDEX"
  ln -s "releases/$NEWR" "$H/app"; echo $P1 > "$H/review.active"
  admin "$NEWR" swap -home "$H" > "$H/boot.json" 2>&1
  [ "$(cat "$H/review.active")" = $P2 ] || { echo "swap gate: the review server did not come up:"; head -c 400 "$H/boot.json"; echo; tail -5 "$H/review-$P2.log"; exit 1; }
  echo "swap gate: review server on $P2 with the candidate's pages (main's programs)"
  SWAP_GATE_PORT=$P2 SWAP_GATE_HOME=$H SWAP_GATE_MAIN_PAGE="$H/releases/$BASE/review/index.html" SWAP_GATE_CAND_PAGE="$H/releases/$NEWR/review/index.html" \
    bash -c "${SWAP_GATE_PAGE_CMD:-true}" || exit $?
  [ -n "${SWAP_GATE_NO_BUDGET:-}" ] || budget $P2
  exit $?
fi
# main as the live server: main's own admin swaps it up (nothing live yet on P1, so it starts on P2)
ln -s "releases/$BASE" "$H/app"; echo $P1 > "$H/review.active"
admin "$BASE" swap -home "$H" > "$H/boot.json" 2>&1
[ "$(cat "$H/review.active")" = $P2 ] || { echo "swap gate: main itself did not swap up:"; head -c 400 "$H/boot.json"; echo; tail -5 "$H/review-$P2.log"; exit 1; }
# tier 3: the candidate's own SQL on the copy, while main's server runs on it (the order of a live release)
for f in ${SWAP_GATE_SQL:-}; do
  [ -f "$CAND/$f" ] || { echo "swap gate: $f is listed as new SQL and is not in the candidate: not tested, so not passed"; exit 1; }
  # as main's files above: a file that cannot run in one transaction (CONCURRENTLY, VACUUM, its own COMMIT) runs as live runs it
  one=-1; grep -qiE '^[[:space:]]*(COMMIT[[:space:]]*;|VACUUM)|CONCURRENTLY' "$CAND/$f" && one=
  psql "$LDSN" -X -q $one -v ON_ERROR_STOP=1 -f "$CAND/$f" > "$H/sql.txt" 2>&1 || { echo "swap gate: $f does not apply on the test database:"; tail -8 "$H/sql.txt"; exit 1; }
  echo "swap gate: $f applied to this run's copy"
done
# the release: app moves to the candidate, its admin swaps as on the live server
ln -sfn "releases/$NEWR" "$H/app"
t0=$(date +%s)
QA_SWAP_SHADOW_READS="${SWAP_GATE_READS:-}" admin "$NEWR" swap -home "$H" > "$H/swap.json" 2> "$H/swap.err"
rc=$?; dt=$(( $(date +%s) - t0 ))
active=$(cat "$H/review.active")
python3 - "$H/swap.json" "$active" "$dt" "$BASE" "$NEWR" "$P1" <<'PY'
import json, sys
p, active, dt, base, new, want = sys.argv[1:]
try:
    d = json.load(open(p))
except Exception as e:
    print(f"swap gate: no answer from the swap ({e})"); sys.exit(1)
if not isinstance(d, dict):
    print(f"swap gate: the swap answered {str(d)[:300]}"); sys.exit(1)
sh = d.get("shadow") or {}
if not isinstance(sh, dict):
    sh = {"skipped": str(sh)}
if d.get("ok") and active == want:
    print(f"swap gate: {base} -> {new} switched in {dt} s; compare: {sh.get('people')} people, {sh.get('reads')} reads, "
          f"{sh.get('seconds', 0):.0f} s{', ' + sh['limited'] if sh.get('limited') else ''}{', skipped: ' + sh['skipped'] if sh.get('skipped') else ''}")
    sys.exit(0)
print(f"swap gate: {base} -> {new} NOT switched ({dt} s): {d.get('error') or d}")
sys.exit(1)
PY
ok=$?
[ $ok = 0 ] || { echo "--- new review server log:"; grep -E "panic|error|review \(go\)" "$H/review-$P1.log" | head -8 | cut -c1-240; }
# each reviewer's own list follows the leader's gives and take-backs (2026-12-17: the review page reads its news by
# number; a take-back that shared its give's number could be missed): the candidate's own check, on this run's copy,
# against the candidate's review server now live. A candidate without the check (branched before it) skips it.
if [ $ok = 0 ] && [ -f "$CAND/qa/deploy/reviewer_lists_check.py" ]; then
  python3 "$CAND/qa/deploy/reviewer_lists_check.py" --dsn "$LDSN" --review "http://127.0.0.1:$active" 2>&1 | sed 's/^/swap gate: lists: /'
  ok=${PIPESTATUS[0]}
fi
if [ $ok = 0 ] && [ -z "${SWAP_GATE_NO_BUDGET:-}" ]; then budget "$active"; ok=$?; fi
# one more check on this run's copy, after everything else (it may write the copy: the copy is dropped): the command gets
# --review URL --dsn DSN. Used by crowd_test.sh (200 reviewers at once), never by a merge.
if [ $ok = 0 ] && [ -n "${SWAP_GATE_AFTER:-}" ]; then
  $SWAP_GATE_AFTER --review "http://127.0.0.1:$active" --dsn "$LDSN" 2>&1 | sed 's/^/swap gate: after: /'
  ok=${PIPESTATUS[0]}
fi
exit $ok
