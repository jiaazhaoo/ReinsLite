#!/usr/bin/env bash
# live_copy.sh [--force]: the weekly copy of ReadyMap's live data for the merge gate (user 2026-12-17: weekly, gate use
# only -- nothing served from it, nothing sent back to AWS).
#
# Reads NOTHING from rmsi-db: it takes the newest weekly backup the database server already writes to our own bucket
# (server_backup.sh db, Sundays 02:45 UTC: s3://rmsi-qa-backups-2026/db/rmsi_automation/*.dump), restores it on the
# test slot's own PostgreSQL (127.0.0.1:55452) as readymap_live_new -- basemap's rows left out (national map data the
# gate does not read) -- and, when the restore holds ReadyMap's tables, puts it in place as readymap_live_tpl, the
# kept database each gate copies (swap_gate.sh). The mark (public.gate_template) is the release that was live when the
# backup was taken, so the gate's roll-forward adds what main has added since.
#
# Runs daily (the timer): a no-op when the newest backup is in already. Skipped (exit 0, said and told) when when the disk has under 60 GB free, or when the machine's
# disk is busy (/proc/pressure/io some avg60 >= 20). Runs at the lowest CPU and IO priority.
set -uo pipefail
FORCE=${1:-}
L=${READYMAP_SLOT:-/data/tmp/readymap/load400k-slot3}
BUCKET=${READYMAP_BACKUP_BUCKET:-s3://rmsi-qa-backups-2026/db/rmsi_automation}
PROFILE=${READYMAP_BACKUP_PROFILE:-rmsi-mgmt}
WORK=/var/tmp/readymap-live-copy
TPL=readymap_live_tpl NEW=readymap_live_new
export LOADDB=postgres; source "$L/env.sh"; ADM=$LDSN
bash "$(dirname "$0")/test_pg.sh" "$L" || true      # down: the checks below fail and tell the owner
say() { echo "live copy: $*"; }
# a skipped or failed copy is told to the owner (2026-12-21: the 12-20 copy was skipped for lack of disk without a word,
# and the gate ran a week on the 12-13 copy); the timer runs daily, so a skipped week is taken up the next day
tell() { python3 "$(dirname "$0")/notify.py" readymap-live-copy warn "ReadyMap gate: live copy not taken" "$1" >/dev/null 2>&1 || true; }
skip() { say "$1"; tell "$1 (the gate keeps using its older copy; the timer tries again tomorrow)"; exit 0; }
fail() { say "$1"; tell "$1"; exit 1; }
exec 9>>"$L/.live_copy.lock"; flock -n 9 || { say "another copy is running"; exit 0; }

newest=$(timeout 120 aws s3 ls --profile "$PROFILE" "$BUCKET/" | awk '{print $4}' | grep -E '\.dump$' | sort | tail -1)
[ -n "$newest" ] || fail "no backup found in $BUCKET (aws s3 ls failed?)"
have=$(psql "${LDSN%/*}/$TPL" -XAtqc "SELECT why FROM public.gate_template ORDER BY at LIMIT 1" 2>/dev/null | sed -n 's/^live copy of //p')
if [ "$have" = "$newest" ] && [ "$FORCE" != --force ]; then say "$newest is in already"; exit 0; fi
free=$(df -BG --output=avail /var/tmp | tail -1 | tr -dc 0-9)
[ "${free:-0}" -ge 60 ] || skip "only ${free} GB free on /var/tmp (60 needed): skipped"
io=$(awk '/^some/{split($3,a,"="); print int(a[2])}' /proc/pressure/io 2>/dev/null || echo 0)
[ "${io:-0}" -lt 20 ] || skip "the disk is busy (io pressure ${io}%): skipped"

t0=$(date +%s)
mkdir -p "$WORK"; trap 'rm -rf "$WORK"' EXIT
timeout 3600 nice -n 19 ionice -c3 aws s3 cp --only-show-errors --profile "$PROFILE" "$BUCKET/$newest" "$WORK/$newest" || fail "download of $newest failed"
say "downloaded $newest ($(du -h "$WORK/$newest" | cut -f1)) in $(( $(date +%s) - t0 )) s"
# the backup's live release: the newest releases.log line before the backup's time (ID readymap FULLSHA in RELEASE)
stamp=$(echo "$newest" | grep -oE '[0-9]{8}-[0-9]{4}'); at="${stamp:0:4}-${stamp:4:2}-${stamp:6:2}T${stamp:9:2}:${stamp:11:2}"
printf 'awk -v t=%s %s /srv/qa/releases.log\n' "$at" "'\$1 < t && / release /{id=\$3} END{print id}'" > "$WORK/rel.sh"   # remote: only as bash -s < file
rel=$(timeout 60 ssh -o BatchMode=yes rmsi-web bash -s < "$WORK/rel.sh" 2>/dev/null)
sha=$( [ -n "$rel" ] && git -C "${READYMAP_REPO:-/env/code/readymap}" rev-parse -q --verify "$rel^{commit}" 2>/dev/null )
[ -n "$sha" ] || fail "could not tell which release was live at $at (got '$rel'): not put in place"

psql "$ADM" -XAtq -c "DROP DATABASE IF EXISTS $NEW WITH (FORCE)" -c "CREATE DATABASE $NEW" || exit 1
pg_restore -l "$WORK/$newest" | grep -v -E 'TABLE DATA basemap ' > "$WORK/list"
t1=$(date +%s)
nice -n 19 ionice -c3 pg_restore -d "${LDSN%/*}/$NEW" --no-owner --no-privileges -j 4 -L "$WORK/list" "$WORK/$newest" > "$WORK/restore.log" 2>&1
errs=$(grep -c '^pg_restore: error' "$WORK/restore.log")
say "restored in $(( $(date +%s) - t1 )) s, $errs restore errors (roles, extensions the slot lacks)"
grep '^pg_restore: error' "$WORK/restore.log" | sort | uniq -c | sort -rn | head -5 | sed 's/^/live copy:   /'
# it must hold ReadyMap's own data, else it stays out
n=$(psql "${LDSN%/*}/$NEW" -XAtqc "SELECT (SELECT count(*) FROM readymap_gate.users) || ' users, ' || (SELECT count(*) FROM readymap_review.events) || ' review events'" 2>&1) \
  || fail "the restore of $newest lacks ReadyMap's tables ($n): not put in place"
psql "${LDSN%/*}/$NEW" -XAtq -c "CREATE TABLE IF NOT EXISTS public.gate_template (main_sha text NOT NULL, at timestamptz NOT NULL DEFAULT now(), why text)" \
  -c "INSERT INTO public.gate_template (main_sha, why) VALUES ('$sha', 'live copy of $newest')" -c "VACUUM ANALYZE" > /dev/null || exit 1
psql "$ADM" -XAtq -c "DROP DATABASE IF EXISTS $TPL WITH (FORCE)" -c "ALTER DATABASE $NEW RENAME TO $TPL" || exit 1
say "in place as $TPL: $n; live release then ${rel}; size $(psql "$ADM" -XAtqc "SELECT pg_size_pretty(pg_database_size('$TPL'))"); $(( $(date +%s) - t0 )) s in all"
