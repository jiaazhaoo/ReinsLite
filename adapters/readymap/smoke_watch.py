#!/usr/bin/env python3
"""ReadyMap's four chains checked every 15 minutes from this host (readymap-smoke-watch.timer).

Runs ReadyMap's own read-only check (qa/deploy/smoke_chains.sh: sign in, open a case, next case, give-out lists and
counts, QA versions, newest QA version, Task/Daily/People counts; reads only, about 30 s). A failure is checked once
more a minute later (a release swaps services in that time); still failing, it is announced once as a board
notification, and once more when a later run passes again. Nothing is written to ReadyMap or its database.

    smoke_watch.py              one run (the timer)
    SMOKE_SIMULATE_FAIL=1 smoke_watch.py    treat the check as failing (proves the announcement fires once)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from reins import notify  # noqa: E402
from reins.store import connect  # noqa: E402

SMOKE = os.environ.get("SMOKE_CMD", "/env/code/readymap/qa/deploy/smoke_chains.sh")
STATE = Path(os.environ.get("SMOKE_STATE", Path.home() / ".local/state/readymap/smoke_watch.json"))
KEY = "readymap-smoke"
RECHECK_S = 60


def check() -> tuple[bool, str]:
    """(passed, the failing lines or the last line)."""
    if os.environ.get("SMOKE_SIMULATE_FAIL"):
        return False, "FAIL  (simulated) test failure"
    try:
        p = subprocess.run(["bash", SMOKE], capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        return False, "the check did not finish in 240 s"
    lines = (p.stdout + p.stderr).strip().splitlines()
    bad = [ln[:200] for ln in lines if ln.startswith("FAIL")]
    return p.returncode == 0, "\n".join(bad or lines[-3:])


def main() -> int:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = json.loads(STATE.read_text())
    except (OSError, ValueError):
        st = {}
    ok, why = check()
    if not ok:
        time.sleep(0 if os.environ.get("SMOKE_SIMULATE_FAIL") else RECHECK_S)
        ok, why = check()
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    if not ok and not st.get("open"):
        notify.send(connect(ensure=False), KEY, "action", "ReadyMap: a chain check fails on the live site",
                    f"{why}\n\nFailed twice a minute apart ({now}). Reviewers or leaders cannot do this step now. "
                    f"Run bash {SMOKE} to see it; if it started with a release, roll that release back.", cooldown_min=0)
        st["open"] = now
    elif ok and st.get("open"):
        notify.send(connect(ensure=False), KEY + ":clear", "info", "ReadyMap: chain checks pass again",
                    f"failing since {st['open']}, passing at {now}", cooldown_min=0)
        st["open"] = None
    st["last"] = {"at": now, "ok": ok}
    STATE.write_text(json.dumps(st))
    print(f"{now} {'PASS' if ok else 'FAIL'}" + ("" if ok else f": {why.splitlines()[0] if why else ''}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
