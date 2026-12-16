#!/usr/bin/env bash
# swap_gate.sh CAND_WORKTREE: ReadyMap's real release swap on the test slot, as part of the merge gate (2026-12-16:
# two releases failed on live in the swap -- a readiness check the new review server could not pass, then a crash in
# every reviewer's own list -- and neither was seen before the release).
#
# main's review program is swapped up as the live one (port 18122); the candidate's admin then does exactly what the live
# release does (`admin swap -home H`, review servers started by $QA_REVIEW_CTL): build the view, start the candidate's
# review server on the other port, wait for it to be ready, compare it with main's for every reviewer and leader (the swap's
# shadow compare), and switch. Exit 0 only when the swap switched. Data: the slot's 40k database (synthetic cases,
# held cases on no list included). No slot on this machine: skipped (exit 0, said so).
set -uo pipefail
CAND=${1:?candidate worktree}
L=${READYMAP_SLOT:-/data/tmp/readymap/load400k-slot3}
MAIN_REPO=${READYMAP_REPO:-/env/code/readymap}
[ -d "$L" ] && [ -f "$L/env.sh" ] || { echo "swap gate: no test slot at $L: skipped"; exit 0; }
[ -n "${SWAP_GATE_LOCKED:-}" ] || exec env SWAP_GATE_LOCKED=1 flock -w 3600 "$L/.gate.lock" bash "$0" "$@"
export LOADDB=readymap_load40k; source "$L/env.sh"
BASE=$(git -C "$MAIN_REPO" rev-parse --short main); NEWR=$(git -C "$CAND" rev-parse --short HEAD)
[ "$BASE" != "$NEWR" ] || NEWR="$NEWR-c"
H=$(mktemp -d "$L/swapgate-XXXX"); trap '[ -n "${SWAP_GATE_KEEP:-}" ] && { cp "$H"/*.json "$H"/swap.err /tmp/ 2>/dev/null; }; [ -x "$H/ctl.sh" ] && { "$H/ctl.sh" stop 18121; "$H/ctl.sh" stop 18122; }; rm -rf "$H"' EXIT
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
# the case state the candidate expects (its live script, on the slot's database)
PGUSER=load PGPASSWORD=$(cat "$L/.pgpw") bash "$CAND/qa/deploy/case_state_live_20261211.sh" --apply --local 55452 "$LOADDB" --max-io 60 > "$H/live.txt" 2>&1 \
  || { echo "swap gate: the case state script failed:"; tail -5 "$H/live.txt"; exit 1; }
cat > "$H/ctl.sh" <<CTL
#!/usr/bin/env bash
# review server control as qa-review@PORT: start/restart/stop the program of the release app points at now
a=\$1; p=\$2; pf=$H/review-\$p.pid
[ -s \$pf ] && kill \$(cat \$pf) 2>/dev/null && sleep 2; rm -f \$pf
[ \$a = stop ] && exit 0
r=\$(readlink -f $H/app)
QA_GEOS_LIB=/usr/lib/x86_64-linux-gnu/libgeos_c.so.1 QA_STORE=pg QA_SQL_DSN="$LDSN" BASEMAP_DSN="$LDSN" MALLOC_ARENA_MAX=2 \
  OS_WINDOW_API_URL= OS_API_KEY= GOMEMLIMIT=2GiB CASE_PREFIX= TILE_DIR=$L/tiles \
  setsid \$r/bin/review -listen 127.0.0.1:\$p -eval $H/view-\$p -review-dir $H/review -db $H/review/review.db -case \
  -geos /usr/lib/x86_64-linux-gnu/libgeos_c.so.1 > $H/review-\$p.log 2>&1 < /dev/null & echo \$! > \$pf
CTL
chmod +x "$H/ctl.sh"
# main as the live server: main's own admin swaps it up (nothing live yet on 18121, so it starts on 18122)
ln -s "releases/$BASE" "$H/app"; echo 18121 > "$H/review.active"
QA_REVIEW_CTL=$H/ctl.sh QA_REVIEW_PORTS=18121,18122 QA_STORE=pg QA_HOME=$H QA_SQL_DSN="$LDSN" "$H/releases/$BASE/bin/admin" swap -home "$H" > "$H/boot.json" 2>&1
[ "$(cat "$H/review.active")" = 18122 ] || { echo "swap gate: main itself did not swap up:"; head -c 400 "$H/boot.json"; echo; tail -5 "$H/review-18122.log"; exit 1; }
# the release: app moves to the candidate, its admin swaps as on the live server
ln -sfn "releases/$NEWR" "$H/app"
t0=$(date +%s)
QA_REVIEW_CTL=$H/ctl.sh QA_REVIEW_PORTS=18121,18122 QA_STORE=pg QA_HOME=$H QA_SQL_DSN="$LDSN" "$H/releases/$NEWR/bin/admin" swap -home "$H" > "$H/swap.json" 2> "$H/swap.err"
rc=$?; dt=$(( $(date +%s) - t0 ))
active=$(cat "$H/review.active")
python3 - "$H/swap.json" "$active" "$dt" "$BASE" "$NEWR" <<'PY'
import json, sys
p, active, dt, base, new = sys.argv[1:]
try:
    d = json.load(open(p))
except Exception as e:
    print(f"swap gate: no answer from the swap ({e})"); sys.exit(1)
if not isinstance(d, dict):
    print(f"swap gate: the swap answered {str(d)[:300]}"); sys.exit(1)
sh = d.get("shadow") or {}
if not isinstance(sh, dict):
    sh = {"skipped": str(sh)}
if d.get("ok") and active == "18121":
    print(f"swap gate: {base} -> {new} switched in {dt} s; shadow compare: {sh.get('people')} people, {sh.get('reads')} reads, "
          f"{sh.get('seconds', 0):.0f} s{', skipped: ' + sh['skipped'] if sh.get('skipped') else ''}")
    sys.exit(0)
print(f"swap gate: {base} -> {new} NOT switched ({dt} s): {d.get('error') or d}")
sys.exit(1)
PY
ok=$?
[ $ok = 0 ] || { echo "--- new review server log:"; grep -E "panic|error|review \(go\)" "$H/review-18121.log" | head -8 | cut -c1-240; }
exit $ok
