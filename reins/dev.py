"""C2 lifecycle with git: candidate version in its own worktree -> gate -> merge -> released -> release tag.

    reins dev start MODULE SUFFIX --about '...' [--from-batch B --cases ID,ID,...] [--files 'GLOB ...']
    reins dev finish VERSION [--skip-tier T --why '...']
    reins dev abandon VERSION --why '...'
    reins dev release [--note '...']
    reins dev sync [--repo R]                       push main + release tags to [dev] push (finish/release do it too)
    reins dev list

Project settings come from the repo's reins.toml:
    project = "my-pipeline"
    [dev]
    repo = "/path/to/my-pipeline"                  # main worktree
    push = "origin"                                # optional: finish / release / the watchdog publish main + tags
    gate = "python3 bench/gate.py"                 # run in the candidate's worktree; exit 0 = passed. If it writes
                                                   # JSON to $REINS_GATE_OUT, that is recorded as the gate_log row
                                                   # and must be green (see reins/gate.py for the fields)
    [modules.extract]
    about = "pull the fields out of each page"
    files = ["my_pipeline/extract/*"]
"""
from __future__ import annotations

import fnmatch
import json
import re
import os
import time
import contextlib
import subprocess
import tempfile
from pathlib import Path

from . import gate as gatemod, leases, modules
from .store import ReinsError, home, now, session, today, tx

IDENT = ["-c", "user.name=reins", "-c", "user.email=reins@local"]


def ident(cfg: dict | None) -> list[str]:
    """Who signs the merge commits and tags reins makes in a project: [dev] merge_author = "Name <email>" (a project
    whose history must not name the framework, 2026-11-19), else reins."""
    a = ((cfg or {}).get("dev") or {}).get("merge_author") or ""
    if "<" in a and a.rstrip().endswith(">"):
        name, mail = a.rsplit("<", 1)
        return ["-c", f"user.name={name.strip()}", "-c", f"user.email={mail.rstrip().rstrip('>').strip()}"]
    return IDENT


def forbidden_in_history(cfg: dict | None, *texts: str) -> list[str]:
    """[dev] history_forbid = ["word", ...]: words a project keeps out of the branch names and messages reins writes."""
    words = ((cfg or {}).get("dev") or {}).get("history_forbid") or []
    return sorted({w for w in words for t in texts if t and w.lower() in t.lower()})


def git(repo: Path, *args: str, check=True) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode:
        raise ReinsError(f"git {' '.join(args)}: {r.stderr.strip()[-400:]}")
    return r.stdout.strip()


def project_cfg(repo: Path) -> dict:
    import tomllib
    from . import projects
    f = projects.config_file(repo)
    if not f:
        raise ReinsError(f"{repo} has no reins.toml, in the repo or in ReinsLite adapters/ (project = ..., [dev] repo = ..., gate = ...)")
    cfg = tomllib.loads(f.read_text(encoding="utf-8"))
    if "project" not in cfg:
        raise ReinsError(f"{f}: missing project = \"...\"")
    return cfg


def _ensure_module(con, cfg: dict, module: str) -> None:
    if con.execute("SELECT 1 FROM module WHERE name=?", (module,)).fetchone():
        return
    m = cfg.get("modules", {}).get(module)
    if not m:
        raise ReinsError(f"module {module!r} is neither registered nor declared under [modules.{module}] in reins.toml")
    modules.add(con, module, cfg["project"], m.get("about", module))


def overlaps(con, repo: Path, version: str | None, files: list[str]) -> list[str]:
    """Other live candidates of the same project that have really changed files these globs cover, and were worked on
    in the last 3 days. Declared globs alone are not an overlap (2026-11-02: every core candidate 'overlapped' every
    other through reins/*.py, and a candidate red since 10-22 blocked others for a week)."""
    import datetime as _dt
    tracked = git(repo, "ls-files").splitlines()
    mine = {f for g in files for f in tracked if fnmatch.fnmatch(f, g)}
    out = []
    since = (_dt.datetime.now() - _dt.timedelta(days=3)).isoformat(timespec="seconds")
    for other in con.execute("SELECT v.version, v.branch, v.created FROM module_version v JOIN module m ON m.name=v.module"
                             " WHERE v.status='candidate' AND v.version IS NOT ? AND m.project=?",
                             (version, project_cfg(repo)["project"])):
        recent = con.execute("SELECT MAX(at) FROM session_event WHERE detail LIKE ?", (f"%{other['version']}%",)).fetchone()[0]
        if max(recent or "", other["created"] or "") < since or not other["branch"]:
            continue
        try:
            changed = set(git(repo, "diff", "--name-only", f"main...{other['branch']}").splitlines())
        except Exception:                                                       # noqa: BLE001 -- a branch gone: no overlap
            continue
        ov = sorted(mine & changed)
        if ov:
            out.append(f"{other['version']} also changes {ov[:5]}")
    return out


def adopt(con, worktree: Path, module: str, suffix: str, about: str, files: list[str] | None = None,
          overlap_ok: str | None = None) -> dict:
    """An existing worktree (made before reins, e.g. by a project's own dev tool) becomes a candidate version held by
    this session, so its edits are allowed and its merge goes through reins dev finish."""
    w = Path(git(worktree, "rev-parse", "--show-toplevel"))
    repo = Path(git(w, "rev-parse", "--git-common-dir")).resolve().parent
    if w == repo:
        raise ReinsError("the main worktree is never a candidate: reins dev start makes a branch worktree")
    cfg = project_cfg(repo)
    _ensure_module(con, cfg, module)
    if con.execute("SELECT version FROM module_version WHERE worktree=? AND status='candidate'", (str(w),)).fetchone():
        raise ReinsError(f"{w} is already a registered candidate")
    files = files or cfg.get("modules", {}).get(module, {}).get("files", [])
    ov = overlaps(con, repo, None, files)
    if ov and not overlap_ok:
        raise ReinsError("overlaps other work: " + "; ".join(ov) + ". Agree an order, or pass --overlap-ok 'why' (recorded)")
    version = modules.new(con, module, suffix, about, w, {"files": files, "adopted_worktree": str(w),
                                                          "overlap_ok": overlap_ok})
    with tx(con):
        con.execute("UPDATE module_version SET worktree=?, branch=? WHERE version=?",
                    (str(w), git(w, "branch", "--show-current"), version))
    leases.acquire(con, f"worktree:{w}", f"develop {version}")
    modules.note(con, version, "adopted", f"{w}" + (f"; overlap accepted: {overlap_ok}" if overlap_ok else ""))
    return {"version": version, "worktree": str(w)}


def start(con, repo: Path, module: str, suffix: str, about: str, from_batch: str | None = None,
          cases: list[str] | None = None, files: list[str] | None = None, overlap_ok: str | None = None,
          issue: int | None = None, line: str | None = None, base: str | None = None) -> dict:
    cfg = project_cfg(repo)
    bad = forbidden_in_history(cfg, suffix, about)
    start_ref = "main"
    if line:
        start_ref = line_branch(repo, cfg, line, base)
    elif base:
        raise ReinsError("--base needs --line NAME: a maintenance line is cut from the tag once and named")
    if bad:
        raise ReinsError(f"{', '.join(bad)}: this project keeps these words out of its history ([dev] history_forbid); "
                         "say it another way in the suffix and --about")
    _ensure_module(con, cfg, module)
    if issue is not None:
        from . import issues
        row = issues.get(con, issue)
        if row["status"] not in ("open", "in_progress"):
            raise ReinsError(f"issue #{issue} is {row['status']}")
        from_batch, cases = (row["batch_id"] or None), json.loads(row["cases"])     # a module / service issue has no batch
    files = files or cfg.get("modules", {}).get(module, {}).get("files", [])
    if from_batch:
        from . import batches
        b = batches.get(con, from_batch)
        members = {r[0] for r in con.execute("SELECT case_id FROM batch_case WHERE batch_id=?", (from_batch,))}
        bad = [c for c in (cases or []) if c not in members]
        if bad:
            raise ReinsError(f"cases not in {from_batch}: {', '.join(bad)}")
        if not cases:
            raise ReinsError("--from-batch needs --cases: the failing cases are this version's pilot set")
    ov = overlaps(con, repo, None, files)
    if ov and not overlap_ok:
        raise ReinsError("overlaps other work: " + "; ".join(ov) + ". Agree an order, or pass --overlap-ok 'why' (recorded)")
    pins = {"files": files, "from_batch": from_batch, "pilot_cases": cases or [], "forked_from_session": session(),
            "overlap_ok": overlap_ok, "issue": issue}
    if line:
        pins["line"] = line
    version = modules.new(con, module, suffix, about, repo, pins)
    if issue is not None:
        from . import issues
        issues.take(con, issue, version)
    wt = repo.parent / f"{repo.name}-wt-{version}"
    branch = f"feat/{version}"
    tracked = git(repo, "ls-files").splitlines()
    mine = {f for g in files for f in tracked if fnmatch.fnmatch(f, g)}
    warnings = []
    for other in con.execute("SELECT v.version, v.pins, v.session FROM module_version v JOIN module m ON m.name=v.module"
                             " WHERE v.status='candidate' AND v.version<>? AND m.project=?", (version, cfg["project"])):
        theirs = {f for g in json.loads(other["pins"]).get("files", []) for f in tracked if fnmatch.fnmatch(f, g)}
        ov = sorted(mine & theirs)
        if ov:
            warnings.append(f"{other['version']} (session {other['session']}) also works on {ov[:5]}")
            if other["session"] and other["session"] != session():
                from . import inbox
                wt_owner = leases.holder_of(con, f"worktree:{repo.parent / (repo.name + '-wt-' + other['version'])}")
                inbox.send(con, wt_owner or other["session"], f"{version} also changes files of your {other['version']}",
                           f"{', '.join(ov[:5])}" + (f"; reason given: {overlap_ok}" if overlap_ok else "")
                           + ". Agree an order; the second to finish rebases.")
    git(repo, "worktree", "add", "-b", branch, str(wt), start_ref)
    with tx(con):
        con.execute("UPDATE module_version SET worktree=?, branch=?, commit_sha=? WHERE version=?",
                    (str(wt), branch, git(repo, "rev-parse", start_ref), version))
    leases.acquire(con, f"worktree:{wt}", f"develop {version}")
    modules.note(con, version, "worktree", str(wt))
    return {"version": version, "worktree": str(wt), "branch": branch, "warnings": warnings,
            "pilot_cases": cases or [], "line": line, "from": start_ref}


LINE_NAME = re.compile(r"^[a-z][a-z0-9]{1,30}$")


def line_branch(repo: Path, cfg: dict, line: str, base: str | None = None) -> str:
    """A maintenance line (2026-12-10): a branch line/<NAME> cut once from a release tag, for a part of the project that
    main no longer runs (e2e: AutoRef lives on in the qa-20261203-3 tree, main keeps only input + pool1). Candidates
    branch from it, finish merges into it (never main), release tags it NAME-YYYYMMDD-N -- never the project's release
    prefix, so machines that install the newest release never take a line release by mistake."""
    if not LINE_NAME.match(line or ""):
        raise ReinsError(f"line name {line!r}: lower-case letters and digits, 2-31, starting with a letter")
    prefix = (cfg.get("dev") or {}).get("release_prefix") or f"rel-{cfg['project']}"
    if line == prefix or line.startswith(prefix):
        raise ReinsError(f"line name {line!r} would look like the project's own releases ({prefix}-*)")
    br = f"line/{line}"
    have = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", f"refs/heads/{br}"],
                          capture_output=True, text=True).returncode == 0
    if have:
        if base:
            root = git(repo, "rev-parse", f"{base}^{{commit}}")
            if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", root, br]).returncode:
                raise ReinsError(f"{br} exists and does not grow from {base}; leave --base out to keep working on it")
        return br
    if not base:
        raise ReinsError(f"no line {br} yet: cut it once with --base TAG (the release tag it grows from)")
    if not git(repo, "tag", "-l", base):
        raise ReinsError(f"--base {base}: no such tag")
    git(repo, "branch", br, f"{base}^{{commit}}")
    return br


def module_gates(cfg: dict, module: str, changed: list[str]) -> list[tuple[str, dict]]:
    """[(module, gate)] to run: the candidate's own module and every other module whose files the change touches, each
    one that declares [modules.<m>.gate] (cmd, benchmark). Empty: no module declares one -> the project-wide gate."""
    mods = cfg.get("modules", {}) or {}
    out = []
    for m, spec in mods.items():
        g = (spec or {}).get("gate")
        if not isinstance(g, dict) or not g.get("cmd"):
            continue
        hit = m == module or any(fnmatch.fnmatch(f, pat) for f in changed for pat in (spec.get("files") or []))
        if hit:
            out.append((m, g))
    out.sort(key=lambda x: (x[0] != module, x[0]))                    # the candidate's own module first
    seen, once = set(), []                                             # two modules sharing one gate cmd run it once
    for m, g in out:
        if g["cmd"] not in seen:
            seen.add(g["cmd"])
            once.append((m, g))
    return once


def _gate_claim(con, version: str, rule: dict, wait_h: float) -> int:
    """A gate's resource claim (no batch: batch_id 'dev:<version>', no batch events), granted when the budget has room;
    waits up to wait_h hours, then the gate is not run."""
    from . import resources
    cid = resources.request(con, f"dev:{version}", "gate", rule, owner_pid=os.getpid())
    t0, told = time.time(), False
    try:
        while True:
            ok, why_not = resources.try_grant(con, cid)
            if ok:
                return cid
            if not told:
                print(f"reins: {rule['name']} of {version} waits for resources: {why_not} (claim #{cid})", flush=True)
                told = True
            if time.time() - t0 > wait_h * 3600:
                raise ReinsError(f"{rule['name']}: resources not granted within {wait_h:g} h ({why_not}); not merged")
            time.sleep(resources.config()["resources"]["poll_s"] * 2)
    except BaseException:
        resources.release(con, cid, "gate gave up waiting")
        raise


def _run_gate(con, version: str, wt: Path, gate_cmd: str, skip_tier: str | None, why: str | None,
              module: str | None = None, bench: str | None = None, need: dict | None = None,
              turn: bool = False) -> str:
    """Run one gate command in the candidate's worktree; record its JSON result; raise when it is red. A gate that
    declares mem_gb / gpu_gb (need) runs under a resource claim, so the broker grants no batch the GPU on top of it
    and the watchdog never has to kill it (#88: the plan_crop gate was killed at 94% GPU)."""
    need = need or {}
    if need.get("gpu_gb") or need.get("mem_gb"):
        from . import resources
        rule = {"name": f"gate:{module or 'project'}", "stage": None, "match": None, "tags": [],
                "mem_gb": float(need.get("mem_gb") or 0.0), "gpu_gb": float(need.get("gpu_gb") or 0.0)}
        cid = _gate_claim(con, version, rule, float(need.get("wait_h") or 3.0))
        try:
            return _run_gate(con, version, wt, gate_cmd, skip_tier, why, module, bench, turn=turn)
        finally:
            resources.release(con, cid, "gate ended")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, prefix="reins-gate-") as tf:
        out = tf.name
    env = {**os.environ, "REINS_GATE_OUT": out, "REINS_VERSION": version}
    from . import projects
    ad = projects.config_dir(projects.main_checkout(Path(wt)))
    if ad:
        env["REINS_ADAPTER"] = str(ad)                 # the folder of the project's settings: its gate glue lives there
    if module:
        env["REINS_GATE_MODULE"] = module
    if bench:
        env["REINS_GATE_BENCH"] = bench
    if skip_tier:
        if not why:
            raise ReinsError("--skip-tier needs --why (recorded)")
        env["REINS_GATE_SKIP"] = skip_tier
    from . import heavy
    # [dev] machine_turn = true: the gate loads the whole machine (a database copy, speed measured here): one at a
    # time, heavy jobs paused. Other gates (unit tests) run at once and never wait behind it.
    with (heavy.turn(f"{version} ({module or 'gate'})") if turn else contextlib.nullcontext()):
        g = subprocess.run(gate_cmd, shell=True, cwd=str(wt), env=env)
    label = f"{module} gate" if module else "gate"
    if g.returncode:
        modules.note(con, version, "gate_red", f"{label}: exit {g.returncode}")
        raise ReinsError(f"{label} failed (exit {g.returncode}); not merged")
    if Path(out).stat().st_size:
        res = json.loads(Path(out).read_text())
        res.setdefault("skipped", f"{skip_tier}: {why}" if skip_tier else None)
        if module:
            res.setdefault("module", module)
        import inspect
        known = set(inspect.signature(gatemod.record).parameters) - {"con", "version"}
        rec = gatemod.record(con, version, **{k: v for k, v in res.items() if k in known})   # extra keys are the gate's own
        if rec["status"] != "green":
            if rec["hard_worse"]:
                raise ReinsError(f"{label} red on {res['benchmark']}: worse than base on {', '.join(rec['hard_worse'])}"
                                 f"; golden regressions {rec['golden_regressions']}; not merged")
            raise ReinsError(f"{label} red: missed_error {rec['missed_error']} vs baseline {rec['base_missed_error']}, "
                             f"golden regressions {rec['golden_regressions']}; not merged")
        if rec["metrics"]:
            ev = f"{label} green on {res['benchmark']} tiers {res['tiers']}: " + ", ".join(
                f"{k} {m['value']} (base {m.get('base')})" for k, m in rec["metrics"].items())
        else:
            ev = f"{label} green on {res['benchmark']} tiers {res['tiers']}: missed_error {rec['missed_error']} " \
                 f"(base {rec['base_missed_error']}), review_load {rec['review_load']} (base {rec['base_review_load']})"
        if rec["cases_rerun"] is not None:
            ev += f"; downstream re-ran {rec['cases_rerun']} cases, reused {rec['cases_reused']}"
    else:
        ev = f"{label} command exit 0 ({gate_cmd})"
    if skip_tier:
        ev += f"; tier {skip_tier} skipped: {why}"
    return ev


def finish(con, version: str, skip_tier: str | None = None, why: str | None = None) -> dict:
    row = modules.get(con, version)
    if row["status"] != "candidate":
        raise ReinsError(f"{version} is {row['status']}")
    wt = Path(row["worktree"] or "")
    if not wt.exists():
        raise ReinsError(f"worktree {wt} is missing")
    leases.check(con, f"worktree:{wt}")
    repo = Path(git(wt, "rev-parse", "--git-common-dir")).resolve().parent
    cfg = project_cfg(repo)
    if git(wt, "status", "--porcelain"):
        raise ReinsError(f"{wt} has uncommitted changes: commit them first")
    line = json.loads(row["pins"] or "{}").get("line")
    target = f"line/{line}" if line else "main"
    r = subprocess.run(["git", *ident(cfg), "-C", str(wt), "merge", "--no-edit", target], capture_output=True, text=True)
    if r.returncode:
        raise ReinsError(f"merging {target} into {row['branch']} conflicts; resolve in {wt}, commit, finish again")
    gate_cmd = cfg.get("dev", {}).get("gate")
    turn = bool((cfg.get("dev") or {}).get("machine_turn"))
    pre = (cfg.get("dev") or {}).get("precheck")
    if pre:
        # fast local checks first, outside the machine's gate turn (2026-12-21: a unit test that fails in 1 min had
        # waited 30 min in the gate queue); the gate is told they passed and skips them
        t0 = time.time()
        p = subprocess.run(pre, shell=True, cwd=str(wt), env={**os.environ, "REINS_VERSION": version})
        if p.returncode:
            modules.note(con, version, "gate_red", f"precheck: exit {p.returncode}")
            raise ReinsError(f"precheck failed (exit {p.returncode}) in {time.time() - t0:.0f} s; not queued for the gate")
        modules.note(con, version, "finish", f"precheck passed in {time.time() - t0:.0f} s")
        os.environ["REINS_PRECHECK_PASSED"] = "1"
    up = cfg.get("dev", {}).get("upstream") or {}
    base = git(repo, "merge-base", target, row["branch"])
    changed = git(repo, "diff", "--name-only", base, row["branch"]).splitlines()
    gated = [] if line else module_gates(cfg, row["module"], changed)
    if line:
        # a line keeps the tree of its tag: main's module gates and benchmarks do not fit it. [dev] line_gate (or
        # [dev.lines.<NAME>] gate) is its gate; none set = the project gate
        lg = ((cfg.get("dev") or {}).get("lines") or {}).get(line, {}).get("gate") or (cfg.get("dev") or {}).get("line_gate")
        modules.note(con, version, "finish", f"line {line}: changed {len(changed)} files; gate {lg or gate_cmd}")
        evidence = _run_gate(con, version, wt, lg or gate_cmd, skip_tier, why, turn=turn) if (lg or gate_cmd) else "no gate configured"
        evidence = f"line {line}: " + evidence
    elif gated:
        # module gates (2026-10-19): each module whose files changed is scored on its own benchmark by its own gate;
        # the module's gate is responsible for its downstream (re-run only the cases whose outputs changed). The
        # end-to-end [dev].gate / upstream pipeline tier is then not forced: it belongs to a release, not every change.
        modules.note(con, version, "finish", f"changed {len(changed)} files; module gates {', '.join(m for m, _ in gated)}")
        parts = [_run_gate(con, version, wt, g["cmd"], skip_tier, why, module=m, bench=g.get("benchmark"), need=g, turn=turn)
                 for m, g in gated]
        evidence = "; ".join(parts)
    else:
        up_hit = [f for f in changed if any(fnmatch.fnmatch(f, g) for g in up.get("files", []))]
        if up_hit and up.get("gate"):
            if skip_tier == "upstream":
                if not why:
                    raise ReinsError("--skip-tier upstream needs --why (recorded)")
            else:
                gate_cmd = up["gate"]                         # upstream changes need the upstream gate
        modules.note(con, version, "finish", f"changed {len(changed)} files; upstream {up_hit[:6] or 'none'}; gate {gate_cmd}")
        if gate_cmd:
            need = up if gate_cmd == up.get("gate") else (cfg.get("dev") or {})   # [dev.upstream] / [dev] mem_gb, gpu_gb
            evidence = _run_gate(con, version, wt, gate_cmd, skip_tier, why, need=need, turn=turn)
        else:
            evidence = "no gate configured in reins.toml [dev].gate"
    if (cfg.get("dev") or {}).get("merge_message") == "short":
        msg = f"Merge {row['branch']}: {row['about']}\n"            # the gate's evidence stays in reins.db (gate_log)
    else:
        msg = f"Merge {row['branch']}: {row['about']}\n\n{evidence}\n"
    bad = forbidden_in_history(cfg, msg)
    if bad:
        raise ReinsError(f"the merge message would carry {', '.join(bad)} ([dev] history_forbid): not merged")
    if line:
        tmp = repo.parent / f"{repo.name}-line-{line}-merge"
        git(repo, "worktree", "remove", "--force", str(tmp), check=False)
        git(repo, "worktree", "add", str(tmp), target)
        try:
            r = subprocess.run(["git", *ident(cfg), "-C", str(tmp), "merge", "--no-ff", "-m", msg, row["branch"]],
                               capture_output=True, text=True)
        finally:
            git(repo, "worktree", "remove", "--force", str(tmp), check=False)
    else:
        # the checkout must stand on the target branch: on a detached HEAD the merge lands off the branch, sync pushes
        # the branch without it, and the release is lost while reported (2026-12-20, two merges lost)
        on = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--quiet", "--short", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
        if on != target:
            raise ReinsError(f"{repo} is on {on or 'a detached HEAD'}, not {target}: not merged. Put it back with "
                             f"`git -C {repo} switch {target}` (fast-forward {target} first if HEAD holds merges), "
                             "and never check out another ref in the main checkout")
        r = subprocess.run(["git", *ident(cfg), "-C", str(repo), "merge", "--no-ff", "-m", msg, row["branch"]],
                           capture_output=True, text=True)
    if r.returncode:
        raise ReinsError(f"merge into {target} failed: {r.stderr[-400:]}")
    pushed = sync(con, repo, cfg)                                  # [dev] push = "origin": publish the merge
    if pushed.get("remote"):
        evidence += f"; pushed to {pushed['remote']}" if pushed["ok"] else f"; push to {pushed['remote']} FAILED: {pushed['error']}"
    am = (cfg.get("dev") or {}).get("after_merge")
    if am and not line and pushed.get("ok", True):
        # [dev] after_merge = "CMD" (2026-12-22, ReadyMap's release train: the full test once on main, then the release):
        # started detached in the repo, never waited for; it outlives this command and ignores the hang-up of its shell
        import signal
        log = home() / "after_merge.log"
        with open(log, "a") as fh:
            fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {version} merged: {am}\n"); fh.flush()
            subprocess.Popen(am, shell=True, cwd=str(repo), stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
                             env={**os.environ, "REINS_VERSION": version})
        evidence += f"; after merge: {am.split()[0]} started (log {log})"
    from . import artifacts
    head = git(wt, "rev-parse", "--short", "HEAD")
    # prompt / model versions as this candidate has them; a maintenance line keeps an older tree, which the project's
    # artifact paths (they describe main) do not fit: nothing is pinned for it
    arts = {} if line else artifacts.scan(con, wt, cfg, head)
    mine = (cfg.get("modules", {}).get(row["module"], {}))
    pinned = [arts[f"prompt:{p}"] for p in mine.get("prompts", []) if f"prompt:{p}" in arts] + \
             [arts[f"model:{m}"] for m in mine.get("models", []) if f"model:{m}" in arts] + \
             [arts[f"weights:{w}"] for w in mine.get("weights", []) if f"weights:{w}" in arts] + \
             [arts[f"tool:{t}"] for t in mine.get("tools", []) if f"tool:{t}" in arts]
    modules.release(con, version, evidence)
    with tx(con):
        pins = json.loads(con.execute("SELECT pins FROM module_version WHERE version=?", (version,)).fetchone()[0])
        pins["artifacts"] = pinned
        con.execute("UPDATE module_version SET commit_sha=?, pins=? WHERE version=?",
                    (git(repo, "rev-parse", target), json.dumps(pins, sort_keys=True), version))
        _unbind_sessions(con, version, row["module"])
    for name in pinned:
        if artifacts.get(con, name)["status"] == "candidate":
            artifacts.set_status(con, name, "active", f"released with {version}")
    evidence += ("; artifacts " + ", ".join(pinned)) if pinned else ""
    for m, spec in (project_cfg(repo).get("modules") or {}).items():   # the module line on the board follows reins.toml
        cur = con.execute("SELECT about FROM module WHERE name=?", (m,)).fetchone()
        if cur and spec.get("about") and spec["about"] != cur["about"]:
            try:
                modules.describe_module(con, m, spec["about"])
            except ReinsError:
                pass
    for wf in ([] if line else (project_cfg(repo).get("workflows") or {})):          # the workflow follows production: new version if anything moved
        try:
            fr = artifacts.freeze_workflow(con, repo, project_cfg(repo), wf)
            evidence += f"; {fr['name']}" + (" (new)" if fr["new"] else "")
        except ReinsError as e:
            evidence += f"; workflow {wf} not refrozen: {e}"
    from . import issues
    issues.fixed(con, version)
    git(repo, "worktree", "remove", "--force", str(wt), check=False)
    git(repo, "branch", "-d", row["branch"], check=False)
    leases.release(con, f"worktree:{wt}", force=True)
    return {"version": version, "main": git(repo, "rev-parse", "--short", target), "into": target, "evidence": evidence}


def _unbind_sessions(con, version: str, module: str) -> None:
    """The work is over: sessions bound to this version (or this session, to its module) stop showing as in progress."""
    con.execute("UPDATE session SET version=NULL, module=NULL, role='analysis' WHERE version=? OR (id=? AND module=?)",
                (version, session(), module))


def abandon(con, version: str, why: str) -> None:
    row = modules.get(con, version)
    if row["status"] != "candidate":
        raise ReinsError(f"{version} is {row['status']}")
    with tx(con):
        con.execute("UPDATE module_version SET status='abandoned' WHERE version=?", (version,))
        _unbind_sessions(con, version, row["module"])
    modules.note(con, version, "abandoned", why)
    if row["worktree"]:
        leases.release(con, f"worktree:{row['worktree']}", force=True)


def release(con, repo: Path, note: str = "", line: str | None = None) -> dict:
    cfg = project_cfg(repo)
    project = cfg["project"]
    day = today()
    src = line_branch(repo, cfg, line) if line else "main"
    with tx(con):
        prefix = line or cfg.get("dev", {}).get("release_prefix") or f"rel-{project}"
        taken = set(git(repo, "tag", "-l", f"{prefix}-{day}-*").split())
        taken |= {r[0] for r in con.execute("SELECT name FROM release WHERE name LIKE ?", (f"{prefix}-{day}-%",))}
        n = 1
        while f"{prefix}-{day}-{n}" in taken:
            n += 1
        name = f"{prefix}-{day}-{n}"
        bad = forbidden_in_history(cfg, note)
        if bad:
            raise ReinsError(f"the release note carries {', '.join(bad)} ([dev] history_forbid): say it another way")
        git(repo, *ident(cfg), "tag", "-a", name, "-m", note or name, src)
        wt = repo.parent / (f"{repo.name}-{name}" if name.startswith("rel-") else f"{repo.name}-rel-{name}")
        git(repo, "worktree", "add", "--detach", str(wt), name)
        subprocess.run(["chmod", "-R", "a-w", str(wt)], check=False)
        probe = next((f for f in wt.rglob("*") if f.is_file()), None)
        if probe is not None and os.access(probe, os.W_OK):
            # /env is NTFS through fuseblk: chmod is accepted and ignored. The tree is protected by the hook alone.
            note = (note + "; " if note else "") + "filesystem ignores chmod: release tree guarded by the reins hook only"
        versions = [r[0] for r in con.execute("SELECT version FROM module_version v JOIN module m ON m.name=v.module"
                    " WHERE m.project=? AND v.status='released' AND json_extract(v.pins, '$.line')=?", (project, line))] if line else \
                   [r[0] for r in con.execute(
            "SELECT version FROM module_version v JOIN module m ON m.name=v.module WHERE m.project=? AND v.status='released'"
            " AND v.day || '-' || printf('%09d', v.seq) = (SELECT MAX(day || '-' || printf('%09d', seq)) FROM module_version x"
            " WHERE x.module=v.module AND x.status='released')", (project,))]
        con.execute("INSERT INTO release (name, project, commit_sha, worktree, note, versions, created, session)"
                    " VALUES (?,?,?,?,?,?,?,?)", (name, project, git(repo, "rev-parse", name), str(wt), note,
                                                  json.dumps(versions), now(), session()))
    pushed = sync(con, repo, cfg)
    return {"name": name, "worktree": str(wt), "versions": versions, "pushed": pushed, "line": line,
            "post_release": post_release(con, cfg, name, wt) if pushed.get("ok") and not line else None}


def post_release(con, cfg: dict, name: str, wt: Path) -> dict | None:
    """reins.toml [dev] post_release = "CMD": run in the new release tree after the push (e.g. publish the release's
    assets, so other machines can install it). REINS_RELEASE / REINS_RELEASE_TREE name it. A failure never undoes the
    release; it is an action notice with the command to run again."""
    cmd = (cfg.get("dev") or {}).get("post_release")
    if not cmd:
        return None
    env = {**os.environ, "REINS_RELEASE": name, "REINS_RELEASE_TREE": str(wt)}
    try:
        r = subprocess.run(cmd, shell=True, cwd=str(wt), env=env, capture_output=True, text=True,
                           timeout=int((cfg.get("dev") or {}).get("post_release_timeout_s", 3600)))
        out = {"cmd": cmd, "ok": r.returncode == 0, "tail": (r.stdout + r.stderr).strip()[-600:]}
    except subprocess.TimeoutExpired:
        out = {"cmd": cmd, "ok": False, "tail": "timed out"}
    if not out["ok"]:
        from . import notify
        notify.send(con, f"post_release:{name}", "action", f"{name}: post-release step failed",
                    f"{out['tail']}\nagain: cd {wt} && REINS_RELEASE={name} REINS_RELEASE_TREE={wt} {cmd}", cooldown_min=0)
    return out


def sync(con, repo: Path, cfg: dict | None = None) -> dict:
    """Publish main and the release tags to [dev] push (e.g. "origin"). Never forces: a remote main this repo does not
    contain is a failure for a person to look at. Any failure is an action notice, so the remote cannot fall behind
    silently (e2e-plan-extract had no push set and sat 121 merges and 5 releases behind, 2026-10-07 to 10-20)."""
    cfg = cfg or project_cfg(repo)
    remote = (cfg.get("dev") or {}).get("push")
    if not remote:
        return {"remote": None, "ok": True, "skipped": "no [dev] push in reins.toml"}
    prefix = (cfg.get("dev") or {}).get("release_prefix") or f"rel-{cfg['project']}"
    tags = git(repo, "tag", "-l", f"{prefix}-*").split()
    lines = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/line/").split()
    for lb in lines:                                               # maintenance lines and their releases (NAME-*)
        tags += git(repo, "tag", "-l", f"{lb.split('/', 1)[1]}-*").split()
    r = subprocess.run(["git", "-C", str(repo), "push", "-q", "--follow-tags", remote, "main", *lines,
                        *[f"refs/tags/{t}" for t in tags]], capture_output=True, text=True, timeout=600)
    out = {"remote": remote, "ok": r.returncode == 0, "tags": len(tags), "main": git(repo, "rev-parse", "--short", "main")}
    if r.returncode:
        out["error"] = r.stderr.strip()[-300:]
        from . import notify
        notify.send(con, f"push:{cfg['project']}", "action", f"{cfg['project']}: push to {remote} failed",
                    f"main {out['main']} is not on {remote}: {out['error']}\nfix it, then: reins dev sync --repo {repo}",
                    cooldown_min=360)
    return out


def sync_all(con, every_h: float = 6) -> list[str]:
    """Watchdog pass: every project with [dev] push is pushed at most every `every_h` hours (catches merges made
    while the network was down, and tags made by hand)."""
    from . import projects
    from .store import home
    mark = home() / "last_push_sync"
    import time
    if mark.exists() and time.time() - mark.stat().st_mtime < every_h * 3600:
        return []
    mark.touch()
    out = []
    for repo, cfg in projects.all_():
        if not (cfg.get("dev") or {}).get("push") or "project" not in cfg:
            continue
        try:
            r = sync(con, repo, cfg)
        except (ReinsError, subprocess.SubprocessError) as e:
            r = {"ok": False, "error": str(e)}
        out.append(f"push {cfg['project']}: {'ok' if r['ok'] else 'FAILED ' + r.get('error', '')[:80]}")
    return out


def remote_login(con, every_h: float = 1) -> list[str]:
    """Watchdog pass, hourly: can each pushed project still reach its remote? (2026-11-03: one rejected push made git's
    credential store delete the token, and every repo silently stopped pushing.) Login lost -> one action notice;
    reachable and local main ahead of the remote's -> push now instead of at the next 6-hourly sync."""
    import os
    import time
    from . import notify, projects
    from .store import home
    mark = home() / "last_remote_login"
    if mark.exists() and time.time() - mark.stat().st_mtime < every_h * 3600:
        return []
    mark.touch()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}       # never wait for a password
    out = []
    for repo, cfg in projects.all_():
        remote = (cfg.get("dev") or {}).get("push")
        if not remote or "project" not in cfg:
            continue
        try:
            r = subprocess.run(["git", "-C", str(repo), "ls-remote", remote, "refs/heads/main"], capture_output=True,
                               text=True, timeout=60, env=env)
        except subprocess.SubprocessError as e:
            r = subprocess.CompletedProcess([], 1, "", str(e))
        key = f"remote-login:{cfg['project']}"
        if r.returncode:
            err = r.stderr.strip()[-200:]
            notify.send(con, key, "action", f"{cfg['project']}: cannot log in to {remote}",
                        f"git ls-remote failed: {err}\nmerges are kept locally and pushed once the login works again"
                        " (credentials: see docs/WORKFLOW.md, GitHub login)", cooldown_min=360)
            out.append(f"login {cfg['project']}: FAILED {err[:80]}")
            continue
        theirs = (r.stdout.split() or [""])[0]
        mine = git(repo, "rev-parse", "main")
        if theirs and theirs != mine and subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", theirs, "main"],
                                                         capture_output=True).returncode == 0:
            p = sync(con, repo, cfg)
            out.append(f"push {cfg['project']} (behind): {'ok' if p['ok'] else 'FAILED'}")
    return out


def adopt_release(con, repo: Path, tag: str, note: str = "") -> dict:
    """An existing git tag with its read-only worktree becomes a registered release (name = the tag)."""
    from . import projects
    cfg = project_cfg(repo) if projects.managed(repo) else None
    project = cfg["project"] if cfg else repo.name
    commit = git(repo, "rev-parse", f"{tag}^{{commit}}")
    wt, best = None, -1
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        lines = dict(l.split(" ", 1) if " " in l else (l, "") for l in block.splitlines())
        if lines.get("HEAD") != commit or lines.get("worktree") == str(repo):
            continue
        # a release tree is detached and usually named after the tag; a branch worktree at the same commit is not one
        score = ("detached" in lines) * 2 + (tag in lines.get("worktree", ""))
        if score > best:
            wt, best = lines["worktree"], score
    if wt and best < 2:
        raise ReinsError(f"only a branch worktree sits at {tag} ({wt}); a release tree must be a detached checkout")
    if not wt:
        raise ReinsError(f"no worktree checked out at {tag} ({commit[:9]}); release trees must exist read-only")
    with tx(con):
        if con.execute("SELECT 1 FROM release WHERE name=?", (tag,)).fetchone():
            raise ReinsError(f"release {tag} already registered")
        con.execute("INSERT INTO release (name, project, commit_sha, worktree, note, versions, created, session)"
                    " VALUES (?,?,?,?,?,?,?,?)", (tag, project, commit, wt, note or git(repo, "tag", "-l", "--format=%(contents:subject)", tag),
                                                  "[]", now(), session()))
    return {"name": tag, "commit": commit[:9], "worktree": wt}


def list_(con, project: str | None = None) -> dict:
    q = "SELECT v.*, m.project FROM module_version v JOIN module m ON m.name=v.module"
    args = ()
    if project:
        q += " WHERE m.project=?"; args = (project,)
    rows = [dict(r) for r in con.execute(q + " ORDER BY v.module, v.day, v.seq", args)]
    rels = [dict(r) for r in con.execute("SELECT * FROM release" + (" WHERE project=?" if project else "") +
                                         " ORDER BY created DESC LIMIT 5", args)]
    return {"candidates": [r for r in rows if r["status"] == "candidate"],
            "released": [r for r in rows if r["status"] == "released"], "releases": rels}
