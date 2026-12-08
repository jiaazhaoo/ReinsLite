#!/usr/bin/env python3
"""e2e's merge gate since 2026-12-07 (user: 这个仓库以后就主要负责两件事情，input和pool1): the repo's own tests and
pool1's pool-share check, run in the candidate's worktree (the current directory).

    python3 $REINS_ADAPTER/gate_input_pool1.py [--out FILE] [--label VERSION] [--no-share]

  units       pytest -q tests                              hard: no test may fail (base 0)
  pool share  benchmark/pool1_share/check.py (frozen whole packages, judging modules only, no GPU, no paid call):
              cases whose pool differs from the snapshot's baseline -- reported (soft); a change that moves cases
              needs the user's look before it is merged (user 2026-12-03), the gate prints which moved where.
              A candidate without the check (cut before it), --no-share, or REINS_GATE_SKIP=pool_share
              (`reins dev finish V --skip-tier pool_share --why '...'`, user 2026-12-08): not run, recorded as skipped.

Writes reins' module-gate JSON to --out (gate.py passes $REINS_GATE_OUT). Exit 0 when the hard metrics hold.
It replaces benchmark/judge_hmlr/gate.py, which scored the AI judges -- code the repo no longer keeps at its top level.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

GEO_PY = os.environ.get("GEO_PY", "/env/code/plot-reasoning/GeoPlanAgent/.venv/bin/python")
SHARE = Path("benchmark/pool1_share/check.py")


def units() -> tuple[int, int, str]:
    """(failed, passed, last line) of pytest over tests/."""
    r = subprocess.run([GEO_PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], capture_output=True, text=True)
    out = (r.stdout + r.stderr).strip().splitlines()
    last = next((ln for ln in reversed(out) if re.search(r"\b(passed|failed|error)", ln)), out[-1] if out else "")
    print("\n".join(out[-25:]), flush=True)
    failed = sum(int(n) for n in re.findall(r"(\d+) (?:failed|errors?)\b", last))
    passed = sum(int(n) for n in re.findall(r"(\d+) passed\b", last))
    if r.returncode != 0 and failed == 0:          # collection error, crash: count it as a failure
        failed = 1
    return failed, passed, last


def share() -> tuple[int | None, str]:
    """(cases that changed pool, summary) or (None, why not run)."""
    if not SHARE.is_file():
        return None, f"{SHARE} not in this candidate"
    with tempfile.TemporaryDirectory() as td:
        rep = Path(td) / "share.json"
        r = subprocess.run([sys.executable, str(SHARE), "--out", str(rep)], text=True)
        if r.returncode not in (0, 3) or not rep.is_file():
            return -1, f"pool-share check failed (exit {r.returncode})"
        report = json.loads(rep.read_text())
    n = sum(v.get("changed", 0) for v in report.values())
    return n, ", ".join(f"{k} {v.get('changed', 0)}" for k, v in report.items())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--label")
    ap.add_argument("--no-share", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    failed, passed, last = units()
    print(f"{'ok  ' if not failed else 'FAIL'} units: {last}", flush=True)
    metrics = {"units_failed": {"value": failed, "base": 0, "better": "lower", "hard": True},
               "units_passed": {"value": passed, "base": None, "better": "higher", "hard": False}}
    skipped = None
    if a.no_share or os.environ.get("REINS_GATE_SKIP") == "pool_share":
        skipped = "pool-share check not run (" + ("--no-share" if a.no_share else "--skip-tier pool_share") + ")"
    else:
        changed, detail = share()
        if changed is None:
            skipped = f"pool-share check not run: {detail}"
        elif changed < 0:
            metrics["pool_share_check_failed"] = {"value": 1, "base": 0, "better": "lower", "hard": True}
        else:
            metrics["pool1_cases_changed"] = {"value": changed, "base": 0, "better": "lower", "hard": False}
            print(f"{'ok  ' if not changed else 'LOOK'} pool share: {changed} case(s) changed pool ({detail})"
                  + ("" if not changed else " -- the user looks before this is merged"), flush=True)
        if skipped or changed is None or changed < 0:
            print(f"     {skipped or detail}", flush=True)
    hard_bad = [k for k, m in metrics.items() if m.get("hard") and m["value"] > m["base"]]
    result = {"benchmark": "bench-e2e-input-pool1-v1", "tiers": "units,pool_share", "stages_covered": "input,pool1",
              "metrics": metrics, "golden_regressions": 0}
    if skipped:
        result["skipped"] = skipped
    if a.out:
        Path(a.out).write_text(json.dumps(result, indent=1))
    print(f"\n{'PASS' if not hard_bad else 'FAIL ' + ', '.join(hard_bad)}  ({round(time.time() - t0)} s)", flush=True)
    return 0 if not hard_bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
