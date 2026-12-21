"""One gate at a time on this machine, and heavy jobs step aside while it runs.

Why (2026-12-21): gates and a 1.7 TB disk move shared one PC. Each gate measures speed on this machine, so a job
writing to the disk at the same time made a different filter "slow" in every run; three gates at once froze the
desktop. Pausing and resuming by hand went wrong twice (a `pgrep -f` pattern matched the caller's own shells).

- `turn(label)`: a gate's turn. Waits for the machine's gate lock ($REINS_HOME/gate.lock) -- saying who holds it and
  since when -- then pauses every registered heavy job, and resumes them when the gate ends (also on failure).
  The waiting gate simply waits: nobody has to watch for "the other gate ended" and start the next one.
- `run(argv, why, log)`: start a heavy job detached (own session, SIGHUP ignored) and register it: the safe way.
- `add(pid, why)`: register a heavy job already running (its process group); it is paused by pid, never by a pattern.
  It must ignore SIGHUP: a stopped job whose parent shell exits is sent SIGHUP by the kernel and dies (2026-12-21:
  the /data move died this way while a gate had paused it).
- `resume_left()`: a gate killed hard leaves its paused list behind; the next turn (or `reins heavy resume`) resumes it.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import sys
import time
from pathlib import Path

from .store import home

WAIT_SAY_S = 60            # a waiting gate says so at once and then every WAIT_SAY_S seconds
WAIT_DEADLINE_S = 3 * 3600  # a gate that cannot get its turn in 3 h stops with the holder's name instead of hanging


def _dir() -> Path:
    d = home() / "heavy"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def add(pid: int, why: str) -> dict:
    """Register a running heavy job by pid (its process group is paused). Returns the record."""
    if not why.strip():
        raise ValueError("--why is required: say what the job is")
    if not _alive(pid):
        raise ValueError(f"no process {pid}")
    if not _ignores_hup(pid):
        raise ValueError(f"process {pid} does not ignore SIGHUP: paused during a gate, it dies if its parent shell "
                         f"exits. Start it with `reins heavy run --why ... --log FILE -- COMMAND` (or nohup setsid)")
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        cmd = ""
    rec = {"pid": pid, "pgid": os.getpgid(pid), "why": why, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "cmd": cmd[:300]}
    (_dir() / f"{pid}.json").write_text(json.dumps(rec))
    return rec


def _ignores_hup(pid: int) -> bool:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("SigIgn:"):
                return bool(int(line.split()[1], 16) & 1)   # bit 0 = signal 1 (SIGHUP)
    except OSError:
        pass
    return False


def run(argv: list[str], why: str, log: str) -> dict:
    """Start a heavy job detached: its own session (no terminal, no parent shell to lose), SIGHUP ignored, output to
    LOG; registered so every gate pauses and resumes it."""
    import subprocess
    if not argv:
        raise ValueError("no command")
    with open(log, "ab") as out:
        p = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
    for _ in range(50):                                # the child sets SIG_IGN before exec; wait until it shows
        if _ignores_hup(p.pid) or p.poll() is not None:
            break
        time.sleep(0.02)
    return add(p.pid, why)


def jobs() -> list[dict]:
    """Registered heavy jobs still running (records of ended ones are removed)."""
    out = []
    for f in sorted(_dir().glob("[0-9]*.json")):
        try:
            rec = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if _alive(int(rec["pid"])):
            out.append(rec)
        else:
            f.unlink(missing_ok=True)
    return out


def _signal_group(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def pause(label: str) -> list[int]:
    """SIGSTOP every registered heavy job's process group; remember which, for resume."""
    resume_left()
    groups = sorted({int(r["pgid"]) for r in jobs()} - {os.getpgid(0)})
    done = [g for g in groups if _signal_group(g, signal.SIGSTOP)]
    if done:
        (_dir() / "paused.json").write_text(json.dumps({"groups": done, "by": label, "pid": os.getpid()}))
    return done


def resume_left() -> list[int]:
    """SIGCONT the groups a gate paused (its own end, or one killed before it could resume them)."""
    f = _dir() / "paused.json"
    try:
        groups = json.loads(f.read_text())["groups"]
    except (OSError, ValueError, KeyError):
        return []
    done = [g for g in groups if _signal_group(int(g), signal.SIGCONT)]
    f.unlink(missing_ok=True)
    return done


def holder() -> str:
    try:
        return (home() / "gate.holder").read_text().strip()
    except OSError:
        return "unknown"


@contextlib.contextmanager
def turn(label: str, say=None, deadline_s: float = WAIT_DEADLINE_S):
    """The machine's one gate turn: wait for it (saying who holds it), pause heavy jobs, run, resume."""
    say = say or (lambda m: print(m, file=sys.stderr, flush=True))
    fd = os.open(home() / "gate.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            t0 = time.time()
            say(f"gate: another gate holds this machine ({holder()}): waiting in line")
            while True:
                time.sleep(5)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    waited = time.time() - t0
                    if waited > deadline_s:
                        raise TimeoutError(f"gate: waited {waited / 60:.0f} min for {holder()}; stopped")
                    if int(waited) % WAIT_SAY_S < 5:
                        say(f"gate: still waiting ({waited / 60:.0f} min) for {holder()}")
            say(f"gate: my turn after {(time.time() - t0) / 60:.1f} min")
        (home() / "gate.holder").write_text(f"{label} pid {os.getpid()} since {time.strftime('%H:%M:%S')}")
        paused = pause(label)
        if paused:
            say(f"gate: paused {len(paused)} heavy job(s) for this gate: process groups {paused}")
        try:
            yield
        finally:
            back = resume_left()
            if back:
                say(f"gate: resumed {len(back)} heavy job(s)")
            (home() / "gate.holder").unlink(missing_ok=True)
    finally:
        os.close(fd)                                   # releases the lock
