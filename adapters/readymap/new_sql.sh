#!/usr/bin/env bash
# new_sql.sh REPO RANGE: the forward SQL files (qa/deploy/*.sql, no undo / rollback / unswitch) a range of commits adds and
# its end still has, oldest first. Without rename detection: a file renamed inside the range counts under its new name
# (2026-12-22: a renamed file was listed under its old name, skipped as missing, and the gate passed without running it).
set -euo pipefail
end=${2##*..}
git -C "$1" log --reverse --no-renames --diff-filter=A --format= --name-only "$2" -- 'qa/deploy/*.sql' \
  | { grep -vE 'undo|rollback|unswitch' || true; } | awk 'NF && !s[$0]++' \
  | while read -r f; do if git -C "$1" cat-file -e "${end:-HEAD}:$f" 2>/dev/null; then echo "$f"; fi; done
