"""reins: the command line over the registry. `reins <group> --help` for each group.

  module    add | new | release | retire | note | status | list           C2 module versions
  dev       start | finish | abandon | release | list                     C2 lifecycle with git worktrees
  batch     open | approve | stage-start | mark | stage-end | skip-stage | pause | resume | fail | close | status | list
  run       BATCH STAGE [opts] -- CMD...                                  C7 launcher (supervised, pgid-controlled, detached)
  wait      BATCH [--timeout S]                                           block until the batch's process exits
  ctl       pause | resume [--after-kill] | stop BATCH                    C7/C10 control a running batch
  resources [--json]                                                      C10 machine budget, granted and waiting claims
  config    check                                                         the project's reins.toml is consistent
  case      CASE_ID                                                       C1 one case's whole history
  spend     summary | price | unpriced | reprice MODEL --why | reconcile PROVIDER | weekly | all  C9
  gateway   serve | client add|list|remove | join                          C9 paid-call proxy (holds the key; shared: reins/remote.py)
  watchdog  once | run                                                    C8
  board     serve                                                         C14
  rules     list [rules.toml] | diff OLD NEW                              C7b
  decide    add | list                                                    C13
  lease     list | release RESOURCE                                       C10
  gate      record VERSION ...                                            C5
  notify    list | ack ID...
  lint      PATH...                                                       C0
  bench     init | add-stage | add-input | label | freeze | bump | verify | holdout | list     C4
  threshold set | list                                                    C4 (every threshold carries its n)
  env       snapshot | check | list                                       env-<name>-vN manifests
  review    assign | verdict | import | calibration | candidates | taxonomy      C6
  accept    sample | grade | check | decide | show                        C11
  preflight BATCH                                                         input health check
  deliver   check | register                                              C12 contract check + versioned copy
  rules     freeze                                                        ruleset-<project>-vN
  session   list | show | bind | conflicts                                C15 sessions (kept out of the board)
  issue     open | from-review | list | show | note | verify | close     C16 handoff: a run's problem -> a fix -> back
  artifact  scan | list | show | diff | status                            C17 prompt / model versions
  workflow  freeze | show                                                 C17 workflow-<name>-vN

Project settings come from the nearest reins.toml (project, case_id_pattern, [dev], [modules]).
"""
from __future__ import annotations

import argparse
import os
import re
import json
import sys
import tomllib
from pathlib import Path

from . import (accept, artifacts, batches, bench, decisions, deliver, dev, envs, gate, glossary, issues, leases, modules,
               names, notify, preflight, resources, review, rules, runner, sessions, spend)
from .store import ReinsError, connect, tx


def project_root(cwd: Path) -> Path | None:
    """The project's main checkout: the nearest reins.toml above cwd, mapped from a linked worktree (a candidate) back
    to the repository it belongs to, so `reins dev ...` run inside a candidate acts on the project, not on the copy."""
    from . import projects
    return projects.find_root(cwd)


def project_config(cwd: Path) -> dict:
    from . import projects
    return projects.load(project_root(cwd))


def _key(cfg) -> str | None:
    """The project's own name for the case key column (reins.toml case_key), read alongside case_id."""
    return cfg.get("case_key")


def _scope_args(x) -> None:
    x.add_argument("--scope", help="what the batch covers, 1-4 parts joined by '-' (reins.toml [batch] scope names them)")
    x.add_argument("--council", help=argparse.SUPPRESS); x.add_argument("--wp", help=argparse.SUPPRESS)   # older spelling


def _scope(args, cfg) -> str:
    """--scope, or the older --council X --wp Y (joined); checked against the parts the project declares."""
    if args.scope:
        scope = args.scope
    elif args.council and args.wp:
        scope = f"{args.council}-{args.wp}"
    else:
        parts = (cfg.get("batch") or {}).get("scope") or ["scope"]
        raise ReinsError(f"--scope is required: {'-'.join(p.upper() for p in parts)}")
    declared = (cfg.get("batch") or {}).get("scope")
    if declared and len(scope.split("-")) != len(declared):
        raise ReinsError(f"--scope {scope!r}: this project's scope has {len(declared)} parts ({'-'.join(declared)})")
    return names.check_scope(scope)


def _project(args, cfg) -> str:
    p = getattr(args, "project", None) or cfg.get("project")
    if not p:
        raise ReinsError("no project: pass --project or add project = \"...\" to the repo's reins.toml")
    return p


def _pins(items) -> dict:
    out = {}
    for it in items or []:
        if "=" not in it:
            raise ReinsError(f"--pin {it!r}: expected key=value")
        k, v = it.split("=", 1)
        out[k] = v
    return out


def _print_status(st: dict) -> None:
    b = st["batch"]
    flags = " MIXED_VERSION" if b["mixed_version"] else ""
    print(f"{b['batch_id']}  [{b['status']}]{flags}  {b['n_cases']} cases  release={b['release_name'] or '-'}"
          f"  spend ${b['spent']:.3f}/${b['spend_cap']:.2f}")
    print(f"  purpose: {b['purpose']}")
    if b["status_reason"]:
        print(f"  reason:  {b['status_reason']}")
    if b["aliases"]:
        print(f"  also called: {', '.join(b['aliases'])}")
    if b["parent"]:
        print(f"  parent: {b['parent']}")
    for s in st["stages"]:
        acc = s["done"] + s["skipped"] + s["failed"]
        paid = " paid" if s["paid"] else ""
        print(f"  {s['ord']:>2} {s['stage']:<20} {s['status']:<8} {acc:>6}/{b['n_cases']:<6} "
              f"done={s['done']} skipped={s['skipped']} failed={s['failed']} running={s['running']}{paid}  {s['module_version'] or ''}")
    for p in st["processes"]:
        print(f"     process #{p['id']} pgid {p['pgid']} {p['state']} attempt {p['attempt']}  log {p['log_path']}")
    for e in st["recent_events"]:
        print(f"     {e['at']}  {e['event']}  {e['detail'] or ''}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="reins", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("module").add_subparsers(dest="sub", required=True)
    x = m.add_parser("add"); x.add_argument("name"); x.add_argument("--project"); x.add_argument("--about", required=True)
    x = m.add_parser("new"); x.add_argument("module"); x.add_argument("suffix"); x.add_argument("--about", required=True)
    x.add_argument("--pin", action="append")
    x = m.add_parser("release"); x.add_argument("version"); x.add_argument("--gate", required=True)
    x = m.add_parser("retire"); x.add_argument("version"); x.add_argument("--why", required=True)
    x = m.add_parser("note"); x.add_argument("version"); x.add_argument("event"); x.add_argument("detail")
    x = m.add_parser("describe", help="set the one-line description of a module or a module version")
    x.add_argument("name", help="module name or module version"); x.add_argument("--about", required=True)
    x = m.add_parser("status"); x.add_argument("module")
    x = m.add_parser("move", help="a module changes project (its repo was split)")
    x.add_argument("name"); x.add_argument("--project", required=True); x.add_argument("--why", required=True)
    m.add_parser("list")

    d = sub.add_parser("dev").add_subparsers(dest="sub", required=True)
    x = d.add_parser("start"); x.add_argument("module"); x.add_argument("suffix"); x.add_argument("--about", required=True)
    x.add_argument("--from-batch"); x.add_argument("--cases", help="comma-separated case_ids: the pilot set")
    x.add_argument("--files", help="space-separated globs this version touches"); x.add_argument("--repo")
    x.add_argument("--overlap-ok", help="why overlapping another candidate's files is fine (recorded)")
    x.add_argument("--issue", type=int, help="the issue this version fixes; its cases become the pilot set")
    x.add_argument("--line", help="maintenance line NAME: branch from line/NAME (finish merges into it, never main)")
    x.add_argument("--base", help="with --line, the first time: the release tag the line is cut from")
    x = d.add_parser("adopt", help="register an existing worktree as this session's candidate version")
    x.add_argument("worktree", type=Path); x.add_argument("module"); x.add_argument("suffix"); x.add_argument("--about", required=True)
    x.add_argument("--files"); x.add_argument("--overlap-ok")
    x = d.add_parser("finish"); x.add_argument("version"); x.add_argument("--skip-tier"); x.add_argument("--why")
    x.add_argument("--about", help="accepted for convenience: kept as a note on the version")
    x = d.add_parser("abandon"); x.add_argument("version"); x.add_argument("--why", required=True)
    x = d.add_parser("release"); x.add_argument("--note", default=""); x.add_argument("--repo")
    x.add_argument("--line", help="tag the maintenance line line/NAME as NAME-YYYYMMDD-N (no post-release step)")
    x = d.add_parser("sync", help="push main and the release tags to [dev] push (finish and release do it too)")
    x.add_argument("--repo")
    x = d.add_parser("adopt-release"); x.add_argument("tag"); x.add_argument("--note", default=""); x.add_argument("--repo")
    x = d.add_parser("list"); x.add_argument("--project")
    x = d.add_parser("show", help="a module or module version: what it does, its state, and the sessions it came from")
    x.add_argument("name")

    x = sub.add_parser("quality", help="each release's real error rate from human and client verdicts (reins/quality.py)")
    x.add_argument("--project"); x.add_argument("--refresh", action="store_true"); x.add_argument("--json", action="store_true")
    k = sub.add_parser("check", help="what must be true of the registry, checked now (reins/invariants.py)").add_subparsers(dest="sub", required=True)
    x = k.add_parser("state", help="conservation, process agreement, stage order, board visibility")
    x.add_argument("--only", action="append", choices=["conservation", "process", "stage_order", "visible"])
    x.add_argument("--json", action="store_true")
    c = sub.add_parser("config", help="check the nearest reins.toml; change $REINS_HOME/config.toml with a record").add_subparsers(dest="sub", required=True)
    c.add_parser("check")
    x = c.add_parser("set", help="change one value of config.toml (kept and recorded as a decision)")
    x.add_argument("key"); x.add_argument("value"); x.add_argument("--why", required=True); x.add_argument("--by", default="user")
    x.add_argument("--new", action="store_true", help="the key does not exist yet")
    x = c.add_parser("show"); x.add_argument("key", nargs="?")
    c.add_parser("history")
    t = sub.add_parser("train", help="training runs in the ledger (reins/training.py)").add_subparsers(dest="sub", required=True)
    x = t.add_parser("start"); x.add_argument("name"); x.add_argument("--about", required=True); x.add_argument("--weights")
    x.add_argument("--work-dir"); x.add_argument("--cwd"); x.add_argument("--project"); x.add_argument("command", nargs=argparse.REMAINDER)
    t.add_parser("list")
    b = sub.add_parser("batch").add_subparsers(dest="sub", required=True)
    x = b.add_parser("open")
    _scope_args(x)
    for a in ("--purpose", "--cases"):
        x.add_argument(a, required=True)
    x.add_argument("--type", required=True, choices=names.BATCH_TYPES)
    x.add_argument("--stage", action="append", default=[],
                   help="NAME[=MODULE_VERSION][:paid][:cap=USD][:limit=SECONDS], in run order (or --workflow)")
    x.add_argument("--parent"); x.add_argument("--release"); x.add_argument("--alias", action="append")
    x.add_argument("--project"); x.add_argument("--work-dir"); x.add_argument("--cap", type=float, default=0.0)
    x.add_argument("--adopt-dir", help="take a work dir that already holds files on purpose (one line why)")
    x.add_argument("--ruleset"); x.add_argument("--env"); x.add_argument("--config", action="append", type=Path)
    x.add_argument("--input", action="append", type=Path, help="mapping tables and other inputs to hash into provenance")
    x.add_argument("--time-budget", type=float, help="hours for the whole batch; the watchdog reports overruns")
    x.add_argument("--key-fields", help="a case key of several columns, comma-separated (e.g. council,oachargeid,"
                   "further_information_reference): every case row must have them, unique together")
    x.add_argument("--case-column", help="the case set's column that names each case (with --key-fields)")
    x.add_argument("--workflow", help="workflow-<name>-vN: stages, module versions, prompts and models come from it")
    x = b.add_parser("adopt", help="bring a batch that already exists on disk under reins")
    _scope_args(x)
    for a in ("--purpose", "--cases", "--work-dir"):
        x.add_argument(a, required=True)
    x.add_argument("--type", required=True, choices=names.BATCH_TYPES)
    x.add_argument("--stage", action="append", required=True, help="NAME:planned|running|done|skipped, in order")
    x.add_argument("--release"); x.add_argument("--owner", help="session id that owns it"); x.add_argument("--alias", action="append")
    x.add_argument("--project"); x.add_argument("--note", default="")
    x = b.add_parser("probe", help="set the command that prints this batch's progress (board shows it)")
    x.add_argument("batch"); x.add_argument("--cmd", required=True)
    x = b.add_parser("skip-cases", help="mark cases that never enter a stage as skipped")
    x.add_argument("batch"); x.add_argument("stage"); x.add_argument("--file", required=True, type=Path); x.add_argument("--why", required=True)
    x = b.add_parser("approve"); x.add_argument("batch"); x.add_argument("--cap", type=float, required=True)
    x.add_argument("--by", default="user")
    x = b.add_parser("stage-start"); x.add_argument("batch"); x.add_argument("stage")
    x.add_argument("--module-version"); x.add_argument("--output"); x.add_argument("--log")
    x = b.add_parser("mark"); x.add_argument("batch"); x.add_argument("stage"); x.add_argument("--file")
    x.add_argument("case", nargs="?"); x.add_argument("status", nargs="?"); x.add_argument("reason", nargs="?")
    x = b.add_parser("lineage", help="which earlier run each batch repeats, splits or extends (--backfill: fill it in)")
    x.add_argument("batch", nargs="?"); x.add_argument("--backfill", action="store_true")
    x = b.add_parser("stage-end"); x.add_argument("batch"); x.add_argument("stage")
    x.add_argument("--why", help="accepted for convenience: kept as an event on the batch")
    x.add_argument("--checks", type=Path, help="TSV check, ok[, detail]: the project's completeness checks; one failing "
                                               "check ends the stage failed (exit 1)")
    x = b.add_parser("skip-stage"); x.add_argument("batch"); x.add_argument("stage"); x.add_argument("--why", required=True)
    for verb in ("pause", "resume", "fail"):
        x = b.add_parser(verb); x.add_argument("batch"); x.add_argument("--why", required=True)
    x = b.add_parser("close"); x.add_argument("batch")
    x = b.add_parser("abandon", help="give up batches that will not be finished (failed + closed, outputs kept)")
    x.add_argument("batches", nargs="*"); x.add_argument("--why", required=True)
    x.add_argument("--stale", type=float, help="every live batch idle this many hours (listed; add --yes to act)")
    x.add_argument("--type", dest="btype"); x.add_argument("--yes", action="store_true")
    x = b.add_parser("status"); x.add_argument("batch"); x.add_argument("--json", action="store_true")
    x = b.add_parser("list"); x.add_argument("--live", action="store_true")

    x = sub.add_parser("run"); x.add_argument("batch"); x.add_argument("stage", nargs="?", default=None)
    x.add_argument("--self-staged", action="store_true", help="the command reports its own stage boundaries")
    x.add_argument("--module-version")
    x.add_argument("--cwd"); x.add_argument("--retries", type=int); x.add_argument("command", nargs=argparse.REMAINDER)
    x = sub.add_parser("ctl"); x.add_argument("verb", choices=["pause", "resume", "stop"]); x.add_argument("batch")
    x.add_argument("--why", default="")
    x.add_argument("--after-kill", action="store_true", help="resume a batch paused because a process was killed")
    x = sub.add_parser("wait", help="block until the batch's process exits (exit 0 = done, 1 = not done, 2 = timed out)")
    x.add_argument("batch"); x.add_argument("--timeout", type=float)
    h = sub.add_parser("heavy", help="heavy jobs that pause while a gate runs (reins/heavy.py)").add_subparsers(
        dest="sub", required=True)
    x = h.add_parser("add", help="register a running job by pid: it pauses during every gate"); x.add_argument("pid", type=int)
    x.add_argument("--why", required=True)
    x = h.add_parser("run", help="start a job detached (SIGHUP ignored) and register it"); x.add_argument("--why", required=True)
    x.add_argument("--log", required=True); x.add_argument("command", nargs=argparse.REMAINDER)
    h.add_parser("list"); h.add_parser("resume", help="resume jobs a gate left paused")
    x = sub.add_parser("resources", help="machine budget and the live resource claims of every batch")
    x.add_argument("--json", action="store_true")
    x = sub.add_parser("case"); x.add_argument("case_id"); x.add_argument("--provenance", action="store_true")

    s = sub.add_parser("spend").add_subparsers(dest="sub", required=True)
    x = s.add_parser("summary"); x.add_argument("batch")
    x = s.add_parser("price"); x.add_argument("model"); x.add_argument("input_per_m", type=float)
    x.add_argument("output_per_m", type=float); x.add_argument("--source", default="")
    x.add_argument("--cached-input", type=float, help="USD per M input tokens the provider served from its prompt cache")
    x.add_argument("--offpeak", help="UTC window HH:MM-HH:MM with a lower price (may wrap midnight)")
    x.add_argument("--offpeak-factor", type=float, help="share of the price charged in the off-peak window, e.g. 0.5")
    x = s.add_parser("reconcile", help="scale a provider's priced rows in a past window to its real balance drop (a decision)")
    x.add_argument("provider"); x.add_argument("--from", dest="start", required=True); x.add_argument("--to", dest="end", required=True)
    x.add_argument("--why", required=True); x.add_argument("--apply", action="store_true", help="without it: report only")
    x = s.add_parser("reprice", help="re-price a model's 'default'-priced rows from their tokens at its table price (a decision)")
    x.add_argument("model"); x.add_argument("--batch"); x.add_argument("--why", required=True)
    s.add_parser("unpriced", help="models whose ledger rows were booked at the guessed default price")
    s.add_parser("weekly"); s.add_parser("balances", help="poll provider balances now (free endpoints)")
    x = s.add_parser("import", help="add spend history recorded outside the gateway (CSV: day,provider,model,purpose,batch,calls,"
                                    "tokens_in,tokens_out,amount,priced,note)")
    x.add_argument("file", type=Path); x.add_argument("--project"); x.add_argument("--source", required=True,
                                                                                  help="how the rows were made")
    x = s.add_parser("pull", help="read provider bills (RunPod, AWS, Cloudflare; [bills] in config.toml) into spend_import,"
                                  " replacing what an earlier pull wrote for each day")
    x.add_argument("--provider", action="append", choices=["runpod", "aws", "cloudflare"])
    x.add_argument("--since", help="first day YYYY-MM-DD (default: [bills] days before today)")
    x.add_argument("--until", help="day after the last one (default: today, UTC)")
    x = s.add_parser("all", help="everything spent: ledger + imported history, reconciled with provider usage")
    x.add_argument("--json", action="store_true")
    g = sub.add_parser("gateway").add_subparsers(dest="sub", required=True)
    x = g.add_parser("serve"); x.add_argument("--port", type=int)
    gc = g.add_parser("client", help="remote clients of this shared gateway (reins/remote.py)").add_subparsers(dest="csub", required=True)
    x = gc.add_parser("add", help="let another machine spend through this gateway, within its own caps")
    x.add_argument("name"); x.add_argument("--daily-cap", type=float); x.add_argument("--weekly-cap", type=float)
    x.add_argument("--hourly-cap", type=float); x.add_argument("--why", required=True)
    gc.add_parser("list")
    x = gc.add_parser("remove"); x.add_argument("name"); x.add_argument("--why", required=True)
    x = g.add_parser("join", help="send this machine's paid calls to a shared gateway (no keys here)")
    x.add_argument("url"); x.add_argument("--client", required=True); x.add_argument("--token-file", required=True, type=Path)
    x.add_argument("--why", required=True)
    w = sub.add_parser("watchdog").add_subparsers(dest="sub", required=True)
    w.add_parser("once"); x = w.add_parser("run"); x.add_argument("--interval", type=int, default=60)
    x = sub.add_parser("board").add_subparsers(dest="sub", required=True).add_parser("serve"); x.add_argument("--port", type=int)
    x = sub.add_parser("backup"); x.add_argument("--now", action="store_true", help="make one now, whatever the last one's age")
    rp = sub.add_parser("report").add_subparsers(dest="sub", required=True)
    rp.add_parser("deploy"); rp.add_parser("push"); rp.add_parser("login")
    x = rp.add_parser("link"); x.add_argument("--new", action="store_true")
    x = rp.add_parser("revoke"); x.add_argument("code")
    for n in ("xlsx", "publish"):
        x = rp.add_parser(n); x.add_argument("--lang", choices=["en", "zh"]); x.add_argument("--hide", default=None, help="site,spend")
        if n == "xlsx":
            x.add_argument("--out", type=Path)

    r = sub.add_parser("rules").add_subparsers(dest="sub", required=True)
    x = r.add_parser("list"); x.add_argument("path", nargs="?")
    x = r.add_parser("diff"); x.add_argument("old", type=Path); x.add_argument("new", type=Path)
    x.add_argument("--key", help="case column (default: case_id or the project's case_key)"); x.add_argument("--lane", default="lane"); x.add_argument("--json", action="store_true")
    x = r.add_parser("freeze"); x.add_argument("path", type=Path); x.add_argument("--project")
    x.add_argument("--old-lanes", type=Path); x.add_argument("--new-lanes", type=Path)

    bn = sub.add_parser("bench").add_subparsers(dest="sub", required=True)
    x = bn.add_parser("init"); x.add_argument("name"); x.add_argument("--cases", required=True, type=Path)
    x.add_argument("--about", required=True); x.add_argument("--holdout-fraction", type=float, default=0.2)
    x.add_argument("--seed", type=int, default=7); x.add_argument("--project")
    x.add_argument("--unit", default="case", help="what one row is: case (the project's case id) or a module's own unit (page, crop)")
    x = bn.add_parser("adopt"); x.add_argument("name"); x.add_argument("version", type=int); x.add_argument("--path", required=True, type=Path)
    x.add_argument("--cases", required=True, type=Path); x.add_argument("--about", default=""); x.add_argument("--project")
    x.add_argument("--holdout-fraction", type=float, default=0.0); x.add_argument("--seed", type=int, default=7)
    x = bn.add_parser("add-stage"); x.add_argument("name"); x.add_argument("stage"); x.add_argument("--from", dest="src", required=True, type=Path)
    x.add_argument("--module-version", required=True)
    x = bn.add_parser("add-input"); x.add_argument("name"); x.add_argument("--from", dest="src", required=True, type=Path)
    x = bn.add_parser("label"); x.add_argument("name"); x.add_argument("--file", required=True, type=Path)
    x = bn.add_parser("freeze"); x.add_argument("name"); x.add_argument("--changelog", required=True)
    x = bn.add_parser("bump"); x.add_argument("name"); x.add_argument("--changelog", required=True)
    x = bn.add_parser("verify"); x.add_argument("name"); x.add_argument("version", nargs="?", type=int)
    x = bn.add_parser("holdout"); x.add_argument("name"); x.add_argument("--why", required=True); x.add_argument("--tuned", action="store_true")
    bn.add_parser("list")
    x = bn.add_parser("changed"); x.add_argument("name"); x.add_argument("--stage", required=True)
    x.add_argument("--dir", required=True, type=Path); x.add_argument("--version", type=int)
    x.add_argument("--frozen", help="frozen outputs' path inside the benchmark (default stages/<stage>)")
    x.add_argument("--ignore", action="append", default=[]); x.add_argument("--json", type=Path)
    x = bn.add_parser("add-cases"); x.add_argument("name"); x.add_argument("--cases", type=Path); x.add_argument("--issue", type=int)
    x.add_argument("--split", required=True, choices=("dev", "holdout")); x.add_argument("--why", required=True)
    th = sub.add_parser("threshold").add_subparsers(dest="sub", required=True)
    x = th.add_parser("set"); x.add_argument("module"); x.add_argument("name"); x.add_argument("value")
    x.add_argument("--n", type=int, required=True); x.add_argument("--split", default="dev"); x.add_argument("--benchmark")
    x.add_argument("--by", default="user"); x.add_argument("--note", default="")
    x = th.add_parser("list"); x.add_argument("module", nargs="?")
    en = sub.add_parser("env").add_subparsers(dest="sub", required=True)
    for verb in ("snapshot", "check"):
        x = en.add_parser(verb); x.add_argument("name"); x.add_argument("--python", required=True)
        x.add_argument("--asset", action="append")
    en.add_parser("list")
    pg = sub.add_parser("page").add_subparsers(dest="sub", required=True)
    x = pg.add_parser("build"); x.add_argument("batch"); x.add_argument("--cards", required=True, type=Path)
    x.add_argument("--name", required=True); x.add_argument("--title", default=""); x.add_argument("--reviewer", default="")
    x = pg.add_parser("marks"); x.add_argument("batch"); x.add_argument("name"); x.add_argument("--all", action="store_true")
    x.add_argument("--json", action="store_true")
    x = pg.add_parser("list"); x.add_argument("batch", nargs="?")
    rv = sub.add_parser("review").add_subparsers(dest="sub", required=True)
    x = rv.add_parser("assign"); x.add_argument("batch"); x.add_argument("--reviewer", required=True)
    x.add_argument("--cases", required=True); x.add_argument("--queue"); x.add_argument("--round"); x.add_argument("--by", default="user")
    x = rv.add_parser("verdict"); x.add_argument("batch"); x.add_argument("case"); x.add_argument("verdict", choices=review.VERDICTS)
    x.add_argument("--reviewer", required=True); x.add_argument("--error-type"); x.add_argument("--note"); x.add_argument("--target", default="case")
    x = rv.add_parser("import"); x.add_argument("batch"); x.add_argument("--file", required=True, type=Path)
    x = rv.add_parser("calibration"); x.add_argument("batch")
    x = rv.add_parser("candidates"); x.add_argument("batch"); x.add_argument("--out", type=Path)
    x = rv.add_parser("taxonomy"); x.add_argument("path", nargs="?", type=Path)
    ac = sub.add_parser("accept").add_subparsers(dest="sub", required=True)
    x = ac.add_parser("sample"); x.add_argument("batch"); x.add_argument("--lanes", required=True, type=Path)
    x.add_argument("--n", type=int, default=315); x.add_argument("--seed", type=int, default=20261007)
    x.add_argument("--from-lane", default="auto_accept"); x.add_argument("--ideal", type=int, default=3); x.add_argument("--max", type=int, default=6)
    x = ac.add_parser("grade"); x.add_argument("batch"); x.add_argument("--file", required=True, type=Path)
    x = ac.add_parser("check"); x.add_argument("batch"); x.add_argument("--lanes", required=True, type=Path)
    x = ac.add_parser("decide"); x.add_argument("batch"); x.add_argument("--by", default="user"); x.add_argument("--note", default="")
    x.add_argument("--lanes", type=Path)
    x = ac.add_parser("show"); x.add_argument("batch")
    x = sub.add_parser("preflight"); x.add_argument("batch"); x.add_argument("--project-root", type=Path)
    dl = sub.add_parser("deliver").add_subparsers(dest="sub", required=True)
    for verb in ("check", "register"):
        x = dl.add_parser(verb); x.add_argument("file", type=Path); x.add_argument("--batch", required=True)
        x.add_argument("--key", help="case column (default: case_id or the project's case_key)"); x.add_argument("--sheets"); x.add_argument("--required")
        x.add_argument("--allow-missing", type=int, default=0)
    dc = sub.add_parser("decide").add_subparsers(dest="sub", required=True)
    x = dc.add_parser("add"); x.add_argument("text"); x.add_argument("--evidence", required=True); x.add_argument("--by", default="user")
    x.add_argument("--supersedes", type=int); x.add_argument("--project")
    x = dc.add_parser("list"); x.add_argument("--all", action="store_true"); x.add_argument("--project")
    le = sub.add_parser("lease").add_subparsers(dest="sub", required=True)
    le.add_parser("list"); x = le.add_parser("release"); x.add_argument("resource"); x.add_argument("--force", action="store_true")
    x = sub.add_parser("gate").add_subparsers(dest="sub", required=True).add_parser("record")
    x.add_argument("version"); x.add_argument("--benchmark", required=True); x.add_argument("--tiers", required=True)
    x.add_argument("--stages", required=True); x.add_argument("--missed-error", type=int, default=0)
    x.add_argument("--review-load", type=int, default=0); x.add_argument("--base-missed-error", type=int, default=0)
    x.add_argument("--base-review-load", type=int, default=0); x.add_argument("--golden-regressions", type=int, default=0)
    x.add_argument("--diff"); x.add_argument("--skipped")
    x.add_argument("--metrics", type=Path, help="JSON {name: {value, base, better, hard}} (a module gate)")
    x.add_argument("--module")
    n = sub.add_parser("notify").add_subparsers(dest="sub", required=True)
    n.add_parser("list"); x = n.add_parser("ack"); x.add_argument("ids", nargs="+", type=int)
    x = sub.add_parser("lint"); x.add_argument("paths", nargs="+", type=Path)
    se = sub.add_parser("session").add_subparsers(dest="sub", required=True)
    x = se.add_parser("list"); x.add_argument("--all", action="store_true")
    x = se.add_parser("bind"); x.add_argument("--role", required=True, choices=["develop", "run", "experiment", "analysis"])
    x.add_argument("--purpose", required=True); x.add_argument("--module"); x.add_argument("--version"); x.add_argument("--batch")
    x.add_argument("--id", help="session id (default: this session)")
    se.add_parser("conflicts")
    sn = sub.add_parser("sentinel", help="results that look wrong at a stage end (C8b)").add_subparsers(dest="sub", required=True)
    x = sn.add_parser("check"); x.add_argument("batch"); x.add_argument("stage")
    x = sn.add_parser("ack"); x.add_argument("batch"); x.add_argument("stage"); x.add_argument("--why", required=True)
    x = sub.add_parser("tell", help="message another session: the owner of a batch, or one session by id")
    x.add_argument("--batch"); x.add_argument("--to"); x.add_argument("--title", required=True); x.add_argument("body", nargs="?", default="")
    x = sub.add_parser("inbox", help="messages other sessions sent to this one"); x.add_argument("--all", action="store_true")
    x = sub.add_parser("find", help="one lookup: any id (case, batch, release, version, session, issue, path) -> its chain")
    x.add_argument("id"); x.add_argument("--json", action="store_true")
    x = sub.add_parser("take", help="the user gives a batch to this session now (owner told; the running process keeps going)")
    x.add_argument("batch"); x.add_argument("--why", required=True)
    x = se.add_parser("inherit", help="take over the batches and worktrees of the session this one was forked from")
    x.add_argument("--from", dest="src", help="session id (default: the parent of this session)"); x.add_argument("--why", default="")
    iss = sub.add_parser("issue").add_subparsers(dest="sub", required=True)
    x = iss.add_parser("dispatch", help="hand an issue to a headless agent: candidate, fix, gate; it never merges (reins/loop.py)")
    x.add_argument("id", type=int)
    x = iss.add_parser("open"); x.add_argument("--batch"); x.add_argument("--cases", default="")
    x.add_argument("--module"); x.add_argument("--service")
    x.add_argument("--symptom", required=True); x.add_argument("--stage")
    sv = sub.add_parser("service", help="running services: what they serve, from which code (C17)").add_subparsers(dest="sub", required=True)
    x = sv.add_parser("list"); x.add_argument("--all", action="store_true")
    x = sv.add_parser("adopt"); x.add_argument("port", type=int); x.add_argument("--name", required=True)
    x.add_argument("--about", required=True); x.add_argument("--data", action="append"); x.add_argument("--built-by")
    x.add_argument("--module")
    x = sv.add_parser("event"); x.add_argument("name"); x.add_argument("detail")
    x = sv.add_parser("retire"); x.add_argument("name"); x.add_argument("--why", required=True)
    nt = sub.add_parser("note", help="durable facts about a module, a service or the project (C17)").add_subparsers(dest="sub", required=True)
    x = nt.add_parser("add"); x.add_argument("subject"); x.add_argument("text"); x.add_argument("--why", default="")
    x = nt.add_parser("list"); x.add_argument("subject", nargs="?"); x.add_argument("--all", action="store_true")
    x = nt.add_parser("retire"); x.add_argument("id", type=int); x.add_argument("--why", required=True)
    x = sub.add_parser("brief", help="one screen on a module or a service before touching it"); x.add_argument("subject")
    pa = sub.add_parser("paths", help="recorded paths after folders moved ([paths] moves)").add_subparsers(dest="sub", required=True)
    x = pa.add_parser("resolve"); x.add_argument("path")
    pa.add_parser("check")
    x = sub.add_parser("changes", help="the live feed of changes to modules and services")
    x.add_argument("subject", nargs="?"); x.add_argument("--since", default="24h", help="e.g. 2h, 3d")
    x = iss.add_parser("from-review"); x.add_argument("batch"); x.add_argument("--stage", default="check")
    x = iss.add_parser("list"); x.add_argument("--all", action="store_true"); x.add_argument("--batch")
    x = iss.add_parser("show"); x.add_argument("id", type=int)
    x = iss.add_parser("note"); x.add_argument("id", type=int); x.add_argument("text")
    x = iss.add_parser("verify"); x.add_argument("id", type=int); x.add_argument("--by", default="user"); x.add_argument("--note", default="")
    x = iss.add_parser("close"); x.add_argument("id", type=int); x.add_argument("--why", required=True)
    ar = sub.add_parser("artifact").add_subparsers(dest="sub", required=True)
    x = ar.add_parser("scan"); x.add_argument("--repo")
    x = ar.add_parser("list"); x.add_argument("kind", nargs="?", choices=artifacts.KINDS)
    x = ar.add_parser("show"); x.add_argument("name")
    x = ar.add_parser("diff"); x.add_argument("a"); x.add_argument("b")
    x = ar.add_parser("status"); x.add_argument("name"); x.add_argument("status", choices=["candidate", "active", "retired"]); x.add_argument("--why", default="")
    wg = sub.add_parser("weights").add_subparsers(dest="sub", required=True)
    x = wg.add_parser("register", help="a weights file or directory as weights-<name>-vN, with its training record")
    x.add_argument("name"); x.add_argument("--file"); x.add_argument("--dir"); x.add_argument("--about")
    x.add_argument("--run-dir", help="training run directory (results, args)"); x.add_argument("--dataset"); x.add_argument("--note")
    x = wg.add_parser("list")
    x = wg.add_parser("check", help="declared weights exist and are registered versions"); x.add_argument("--repo")
    x = wg.add_parser("push", help="upload the project's trained weights to its [weights_store] (watchdog: every 6 h)")
    x.add_argument("--repo"); x.add_argument("--name", action="append", help="a registered weights version to upload even if undeclared")
    x = wg.add_parser("pull", help="fetch the store's active weights (or --name ...) into --to DIR, sha256-checked")
    x.add_argument("--to", required=True, type=Path); x.add_argument("--name", action="append"); x.add_argument("--repo")
    wf = sub.add_parser("workflow").add_subparsers(dest="sub", required=True)
    x = wf.add_parser("freeze"); x.add_argument("name"); x.add_argument("--repo")
    x = wf.add_parser("show"); x.add_argument("name")
    return ap


def _split_run(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """`reins run ... -- CMD`: everything after the first `--` is the command, untouched. argparse's REMAINDER
    swallowed `--self-staged` when it followed the batch, so the documented `reins run B --self-staged -- CMD` failed
    with "give either a STAGE or --self-staged" and sessions found other spellings by trial (2026-10-22)."""
    if argv and argv[0] == "run" and "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, None


def _run_options(pre: list[str]) -> argparse.Namespace:
    """The options of `reins run` before the `--` (no REMAINDER: options may follow the batch)."""
    p = argparse.ArgumentParser(prog="reins run")
    p.add_argument("batch"); p.add_argument("stage", nargs="?", default=None)
    p.add_argument("--self-staged", action="store_true"); p.add_argument("--module-version")
    p.add_argument("--cwd"); p.add_argument("--retries", type=int)
    a = p.parse_args(pre[1:])
    a.cmd = "run"
    return a


# Commands no session ran from 2026-10-09 to 2026-10-23 and no program, unit file or document names (refactor step 2):
# hidden from help, still working, every use recorded (legacy_use). 14 days without a use and the watchdog opens an
# issue to remove the command (watchdog._legacy).
LEGACY_SINCE = "2026-10-23"
LEGACY = {"batch adopt", "batch close", "batch probe", "batch skip-cases", "bench add-input", "bench add-stage",
          "bench adopt", "bench holdout", "dev adopt-release", "env check", "env list", "gate record", "issue close",
          "issue note", "note list", "notify ack", "report revoke", "session conflicts",
          "spend balances", "spend weekly"}


def _hide_legacy(parser: argparse.ArgumentParser, prefix: str = "") -> None:
    """Take the legacy commands out of the help listings (they still parse)."""
    for act in parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            act._choices_actions = [c for c in act._choices_actions if f"{prefix}{c.dest}".strip() not in LEGACY]
            shown = [n for n in act.choices if f"{prefix}{n}".strip() not in LEGACY]
            act.metavar = "{" + ",".join(shown) + "}"
            for name, sp in act.choices.items():
                if not prefix:
                    _hide_legacy(sp, name + " ")


def _note_legacy(args) -> None:
    key = f"{getattr(args, 'cmd', '')} {getattr(args, 'sub', '') or ''}".strip()
    if key not in LEGACY:
        return
    print(f"reins: '{key}' is a legacy command (unused since {LEGACY_SINCE}); it still works, and this use is recorded "
          f"so it is kept", file=sys.stderr)
    try:
        from contextlib import closing as _closing
        from .store import now as _now, session as _session
        with _closing(connect()) as c:
            c.execute("INSERT INTO legacy_use (at, command, session) VALUES (?,?,?)", (_now(), key, _session()))
            c.commit()
    except Exception:                                                            # noqa: BLE001 -- never blocks the command
        pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    argv, run_cmd = _split_run(argv)
    if run_cmd is not None:
        while run_cmd and run_cmd[0] == "--":              # `-- -- CMD`, a workaround some sessions used
            run_cmd = run_cmd[1:]
        args = _run_options(argv)
        args.command = ["--"] + run_cmd
    else:
        parser = build_parser()
        _hide_legacy(parser)
        args = parser.parse_args(argv)
        _note_legacy(args)
    cwd = Path.cwd()
    cfg = project_config(cwd)
    try:
        if args.cmd == "heavy":
            from . import heavy
            if args.sub == "add":
                print(json.dumps(heavy.add(args.pid, args.why)))
            elif args.sub == "run":
                cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
                print(json.dumps(heavy.run(cmd, args.why, args.log)))
            elif args.sub == "list":
                for r in heavy.jobs():
                    print(f"{r['pid']}\tpgid {r['pgid']}\t{r['at']}\t{r['why']}")
                print(f"gate turn: {heavy.holder() if (heavy.home() / 'gate.holder').exists() else 'free'}")
            else:
                print(f"resumed {heavy.resume_left()}")
            return 0
        if args.cmd == "lint":
            pf = glossary.project_file(project_root(cwd), cfg)
            hits = glossary.lint(args.paths, glossary.load_all(pf))
            for h in hits:
                print(f"{h.where}: {h.word!r} -> {h.hint}")
            print(f"{len(hits)} glossary violations (glossary v{glossary.version()}"
                  f"{' + ' + str(pf) + ' v' + str(glossary.version(pf)) if pf and pf.is_file() else ''})")
            return 1 if hits else 0
        if args.cmd == "config" and args.sub in ("set", "show", "history"):
            from . import settings_edit
            from contextlib import closing as _closing
            if args.sub == "show":
                from .store import config as _config
                v = settings_edit.get(args.key) if args.key else _config()
                print(json.dumps(v, ensure_ascii=False, indent=1)); return 0
            with _closing(connect()) as c:
                if args.sub == "set":
                    r = settings_edit.set_(c, args.key, args.value, args.why, args.by, args.new)
                    print(f"{r['key']}: {r['old']!r} -> {r['new']!r}  (decision #{r['decision']}; previous file {r['kept']})")
                    if r.get("usage"):
                        print(f"  {r['usage']}")
                    print("  running services read config.toml on each pass; the gateway and board pick it up without a restart")
                else:
                    for d in settings_edit.history(c):
                        print(f"#{d['id']:<4} {d['at'][:16]}  {d['text'][8:]}   why: {d['evidence']}")
            return 0
        if args.cmd == "config":
            from . import projects
            probs = projects.check_config(cfg)
            for p in probs:
                print(f"  {p}")
            print(f"{__import__('reins.projects').projects.config_file(project_root(cwd)) or 'no reins.toml'}: "
                  f"{'ok' if not probs else str(len(probs)) + ' problems'}")
            return 1 if probs else 0
        if args.cmd == "gateway" and args.sub == "serve":
            from . import gateway
            gateway.serve(args.port); return 0
        if args.cmd == "gateway":
            from . import remote
            from .store import config as _cfg
            from contextlib import closing as _closing
            with _closing(connect()) as c:
                if args.sub == "join":
                    r = remote.join(c, args.url, args.client, args.token_file, args.why)
                    print(f"paid calls now go to {r['gateway']} as {r['client']} (token {r['token_file']}); "
                          f"restart this machine's gateway: systemctl --user restart reins-gateway")
                elif args.csub == "add":
                    r = remote.add_client(c, args.name, {"hourly_cap": args.hourly_cap, "daily_cap": args.daily_cap,
                                                         "weekly_cap": args.weekly_cap}, args.why)
                    print(f"remote client {r['client']}: caps {r['caps']}; token {'made' if r['new_token'] else 'kept'} in "
                          f"{r['token_file']} -- copy that file to the client machine (never by chat or git), then there: "
                          f"reins gateway join http://<this host>:{_cfg()['gateway_port']} --client {r['client']} "
                          f"--token-file FILE --why '...'")
                elif args.csub == "remove":
                    remote.remove_client(c, args.name, args.why); print(f"remote client {args.name}: token removed, caps 0")
                else:
                    rows = remote.clients(c)
                    for r in rows:
                        print(f"{r['client']:20s} token={'yes' if r['token'] else 'NO'}  caps {r['caps']}  spent {r['spent']}  "
                              f"calls {r['calls']} ({r['cache_hits']} cached)  last {r['last'] or '-'}")
                    if not rows:
                        print("no remote clients")
            return 0
        if args.cmd == "backup":
            from . import upkeep
            from contextlib import closing as _closing
            with _closing(connect()) as c:
                lines = upkeep.backup(c, force=args.now)
            for line in lines or [f"last backup: {upkeep.last_backup() or 'none'} (less than a day old)"]:
                print(line)
            return 0
        if args.cmd == "report":
            from . import report
            if args.sub in ("deploy", "push"):
                r = report.deploy() if args.sub == "deploy" else report.push()
                done = f"not pushed ({r['skipped']})" if r.get("skipped") else "pushed"
                print(f"{r['remote']}: data of {r['packages']} work packages {done}" + (f"; viewer link: reins report link" if args.sub == "deploy" else ""))
                return 0
            if args.sub == "login":
                report.login(); return 0
            if args.sub == "link":
                print("\n".join(report.link(args.new))); return 0
            if args.sub == "revoke":
                print(f"{report.revoke(args.code)} access codes left"); return 0
            hide = None if args.hide is None else {h for h in args.hide.split(",") if h}
            if args.sub == "xlsx":
                lang = args.lang or report.settings()["lang"]
                r = report.build(args.out or report.default_out(lang), lang, hide if hide is not None else set(report.settings()["hide"]))
            else:
                r = report.publish(args.lang, hide)
            print(f"{r['path']}: {', '.join(r['sheets'])}; {r['packages']} work packages, {r['batches']} batches"
                  + (f"; copied to {r['remote']}" if r.get("remote") else ""))
            return 0
        if args.cmd == "board":
            from . import board
            board.serve(args.port); return 0
        if args.cmd == "watchdog":
            from . import watchdog
            if args.sub == "once":
                found = watchdog.once()
                print("\n".join(found) or "nothing to report"); return 0
            watchdog.run(args.interval); return 0
        if args.cmd == "rules" and args.sub != "freeze":
            if args.sub == "list":
                p = Path(args.path) if args.path else __import__("reins.projects").projects.side_file(project_root(cwd) or cwd, "rules.toml")
                print(rules.describe(rules.load(p))); return 0
            d = rules.diff(args.old, args.new, args.key or _key(cfg), args.lane)
            print(json.dumps(d, ensure_ascii=False, indent=1) if args.json else rules.format_diff(d)); return 0
        if args.cmd == "review" and args.sub == "taxonomy":
            print(json.dumps(review.taxonomy(args.path or __import__("reins.projects").projects.side_file(project_root(cwd) or cwd, "review.toml")), indent=1)); return 0

        con = connect()
        if args.cmd == "rules":
            r = rules.freeze(con, args.path, _project(args, cfg), args.old_lanes, args.new_lanes, _key(cfg))
            print(f"{r['name']}" + ("" if r["new"] else "  (unchanged rules: same version)")
                  + (f"\n  lane diff: {r['diff_summary']}  -> {r['diff_path']}" if r.get("diff_summary") else ""))
            return 0
        if args.cmd in ("bench", "threshold", "env", "review", "accept", "preflight", "deliver", "check", "quality", "take", "find", "page"):
            return _measure(con, args, cfg, cwd)
        if args.cmd == "module":
            return _module(con, args, cfg)
        if args.cmd == "dev":
            return _dev(con, args, cfg, cwd)
        if args.cmd == "batch":
            return _batch(con, args, cfg)
        if args.cmd == "train":
            from . import training
            if args.sub == "list":
                for r in training.list_(con):
                    print(f"{r['batch_id']:<44} {r['status']:<8} {r['running_h']:>6} h  {r['weights'] or '-'}  {r['about'][:60]}")
                return 0
            cmd = args.command[1:] if args.command and args.command[0] == "--" else args.command
            if not cmd:
                raise ReinsError("reins train start NAME --about '...' -- COMMAND")
            bid = training.open_(con, args.project or _project(args, cfg), args.name, args.about, args.weights, args.work_dir)
            res = runner.start(con, bid, training.STAGE, cmd, Path(args.cwd or cwd), None, 0)
            print(f"{bid}: training started (supervisor pid {res['supervisor_pid']}); log {res['log']}"
                  + (f"; weights {args.weights} are registered when it ends well" if args.weights else ""))
            return 0
        if args.cmd == "run":
            cmd = args.command[1:] if args.command and args.command[0] == "--" else args.command
            if bool(args.self_staged) == bool(args.stage and args.stage != "--"):
                raise ReinsError("give either a STAGE or --self-staged")
            res = runner.start(con, args.batch, runner.SELF if args.self_staged else args.stage, cmd, Path(args.cwd or cwd),
                               args.module_version, args.retries)
            for w in res["warnings"]:
                print(f"WARNING {w}", file=sys.stderr)
            if "process" in res:
                first = f"live process #{res['process']} (pgid {res['pgid']})"
            elif "waiting_claim" in res:
                first = f"waiting for resources (claim #{res['waiting_claim']}, rule {res['rule']}; reins resources)"
            elif "exited" in res:
                first = f"supervisor already exited ({res['exited']}): see {res['log']}.supervisor"
            else:
                first = "supervisor starting"
            print(f"detached: {first}, supervisor pid {res['supervisor_pid']}; this command returns now and the run "
                  f"goes on without this session\n"
                  + (f"  own systemd scope {res['scope']} (survives a desktop app restart)\n" if res.get("scope") else
                     "  no systemd scope (no user manager answered): it lives in this caller's cgroup\n")
                  + f"  log {res['log']}\n"
                  f"  the batch is marked done when its last stage ends; the process may still be finishing then\n"
                  f"  block until it exits: reins wait {args.batch}   |   reins batch status {args.batch}"
                  f"   |   reins ctl pause|resume|stop {args.batch}")
            return 0
        if args.cmd == "ctl":
            print(runner.ctl(con, args.verb, args.batch, args.why, after_kill=args.after_kill)); return 0
        if args.cmd == "wait":
            r = runner.wait(con, args.batch, args.timeout)
            print(f"{args.batch}: {r['status']}" + (f" ({r['reason']})" if r["reason"] else "")
                  + ("  [timed out; still running]" if r["timed_out"] else ""))
            return 2 if r["timed_out"] else (0 if r["status"] == "done" else 1)
        if args.cmd == "resources":
            v = resources.view(con)
            if args.json:
                print(json.dumps(v, ensure_ascii=False, indent=1)); return 0
            bd = v["budget"]
            print(f"budget: RAM {v['held']['mem']:g} of {bd['mem']:.1f} GB granted (total {bd['mem_total']:.0f} GB x "
                  f"{bd['max_fraction']:g} - reserved)" + (f"; GPU {v['held']['gpu']:g} of {bd['gpu']:.1f} GB" if bd["gpu"] else "; no GPU budget"))
            for c in v["claims"]:
                print(f"  #{c['id']:<5} {c['state']:<8} {c['batch_id']} {c['stage'] or ''} {c['rule']} mem {c['mem_gb']:g} "
                      f"gpu {c['gpu_gb']:g} {' '.join(json.loads(c['tags']))} {('pid ' + str(c['pid'])) if c['pid'] else ''}")
            return 0
        if args.cmd == "case":
            return _case(con, args)
        if args.cmd == "spend":
            if args.sub == "summary":
                print(json.dumps(spend.summary(con, args.batch), ensure_ascii=False, indent=1))
            elif args.sub == "price":
                spend.set_price(con, args.model, args.input_per_m, args.output_per_m, args.source,
                                cached_input_per_m=args.cached_input, offpeak=args.offpeak,
                                offpeak_factor=args.offpeak_factor); print("ok")
            elif args.sub == "reconcile":
                print(json.dumps(spend.reconcile(con, args.provider, args.start, args.end, args.why, args.apply), indent=1))
            elif args.sub == "reprice":
                r = spend.reprice(con, args.model, args.why, args.batch)
                print(f"{r['model']}: {r['rows']} rows re-priced ${r['old_usd']:.4f} -> ${r['new_usd']:.4f}"
                      + (f" in {r['batch']}" if r["batch"] else ""))
            elif args.sub == "unpriced":
                for r in con.execute("SELECT model, batch_id, COUNT(*) n, SUM(amount) usd FROM spend WHERE priced='default'"
                                     " GROUP BY 1, 2 ORDER BY 1, 2"):
                    print(f"{r['model']:<32} {r['batch_id']:<44} {r['n']:>6} calls  ${r['usd']:.4f} (guessed)")
            elif args.sub == "import":
                r = spend.import_history(con, args.file, _project(args, cfg), args.source)
                print(f"imported {r['rows']} rows, ${r['usd']:.2f} (import {r['import_id']})")
            elif args.sub == "pull":
                from . import bills
                bad = 0
                for r in bills.pull(con, args.provider, args.since, args.until):
                    if r["error"]:
                        bad += 1; print(f"{r['provider']:<11} FAILED {r['error']}")
                    else:
                        print(f"{r['provider']:<11} {r['days']} days, {r['rows']} rows, ${r['usd']:.2f}"
                              + (f"  (left to another import: {', '.join(r['skipped'])})" if r["skipped"] else ""))
                return 1 if bad else 0
            elif args.sub == "all":
                a = spend.all_time(con)
                if args.json:
                    print(json.dumps(a, ensure_ascii=False, indent=1)); return 0
                print(f"total ${a['total']:.2f}  (gateway ledger ${a['ledger']:.2f} + imported history ${a['imported']:.2f});"
                      f" unattributed provider usage ${a['unattributed']:.2f}")
                for g in a["by_provider"]:
                    acc = f"  account usage ${g['account_usage']:.2f}, unattributed ${g['unattributed']:.2f}" if g["account_usage"] is not None else ""
                    print(f"  {g['provider']:<12} ${g['usd']:8.2f}{acc}")
                print("by purpose:")
                for g in a["by_purpose"][:15]:
                    print(f"  {g['project'] or '-':<20} {g['purpose']:<26} {g['model']:<32} ${g['usd']:8.2f}")
            elif args.sub == "balances":
                for r in spend.poll_balances(con):
                    print(f"{r['provider']:<12} balance ${r['balance']:.2f}  {r['detail']}" if r["balance"] is not None else f"{r['provider']}: {r['detail']}")
            else:
                for w in spend.weekly(con):
                    print(f"{w['week']}  {w['project']:<22} ${w['usd'] or 0:8.2f}  {w['calls']:>6} calls  {w['hits']:>6} cache hits")
            return 0
        if args.cmd == "decide":
            if args.sub == "add":
                i = decisions.add(con, args.text, args.evidence, args.by, args.project or cfg.get("project"), args.supersedes)
                print(f"decision #{i} recorded")
            else:
                for d in decisions.list_(con, args.project or cfg.get("project"), args.all):
                    sup = f"  [superseded by #{d['superseded_by']}]" if d["status"] == "superseded" else ""
                    print(f"#{d['id']} {d['at'][:10]} ({d['by_whom']}) {d['text']}{sup}\n     evidence: {d['evidence']}")
            return 0
        if args.cmd == "lease":
            if args.sub == "list":
                for l in leases.list_(con):
                    print(f"{l['resource']:<60} {l['holder']}  since {l['since']}  {l['purpose'] or ''}")
            else:
                leases.release(con, args.resource, force=args.force); print("released")
            return 0
        if args.cmd == "gate":
            r = gate.record(con, args.version, benchmark=args.benchmark, tiers=args.tiers, stages_covered=args.stages,
                            missed_error=args.missed_error, review_load=args.review_load,
                            base_missed_error=args.base_missed_error, base_review_load=args.base_review_load,
                            golden_regressions=args.golden_regressions, diff_path=args.diff, skipped=args.skipped,
                            metrics=json.loads(args.metrics.read_text()) if args.metrics else None, module=args.module)
            print(f"gate {r['status']}"); return 0 if r["status"] == "green" else 1
        if args.cmd == "sentinel":
            from . import sentinel
            if args.sub == "check":
                f = sentinel.findings(con, args.batch, args.stage)
                for x in f:
                    print(f"  {x['check']}: {x['detail']}  ({len(x['cases'])} cases)")
                print("nothing stands out" if not f else f"{len(f)} finding(s)")
                return 1 if f else 0
            r = sentinel.ack(con, args.batch, args.stage, args.why)
            print(f"acknowledged {', '.join(r['acknowledged'])}" + ("; stage done again -- resume the batch (reins ctl resume / reins run)" if r["stage_done"] else ""))
            return 0
        if args.cmd in ("tell", "inbox"):
            from . import inbox
            from .store import session as this_session
            if args.cmd == "tell":
                if bool(args.batch) == bool(args.to):
                    raise ReinsError("tell: give exactly one of --batch B (its owner) or --to SESSION")
                if args.batch:
                    mid = inbox.to_batch_owner(con, args.batch, args.title, args.body)
                    print(f"message {mid} to the owner of {args.batch}" if mid else f"{args.batch} has no other owner to tell")
                else:
                    print(f"message {inbox.send(con, args.to, args.title, args.body)} sent")
            else:
                sid = this_session()
                rows = [dict(r) for r in con.execute("SELECT * FROM session_message WHERE to_session=? ORDER BY id DESC LIMIT 50", (sid,))] \
                    if args.all else inbox.unread(con, sid)
                print(inbox.render(rows) if rows else "no messages")
            return 0
        if args.cmd == "session":
            from .store import session as this_session
            if args.sub == "list":
                for s in sessions.list_(con, args.all):
                    last = s["last"]["kind"] + " " + (s["last"]["detail"] or s["last"]["path"] or "")[:60] if s["last"] else "-"
                    print(f"{s['id'][:8]} {s['status']:<6} {s['role'] or '-':<10} {s['title'][:50]:<50} idle {s['idle_min']:>4} min  {last}")
            elif args.sub == "bind":
                sid = args.id or this_session()
                if not sid:
                    raise ReinsError("no session id in the environment; pass --id")
                sessions.bind(con, sid, args.role, args.purpose, args.module, args.version, args.batch); print("bound")
            elif args.sub == "inherit":
                r = sessions.inherit(con, this_session(), args.src, args.why)
                print(f"inherited from {r['from'][:8]}: {len(r['leases'])} leases, batches {r['batches'] or 'none'}")
                for l in r["leases"]:
                    print(f"  {l}")
            else:
                for c in sessions.conflicts(con):
                    print(f"{c['kind']:<16} {', '.join(x[:8] for x in c['sessions']):<20} {c['what']}  {c['detail']}")
            return 0
        if args.cmd == "weights":
            if args.sub == "register":
                spec = {k: v for k, v in (("file", args.file), ("dir", args.dir), ("about", args.about)) if v}
                tr = {k: v for k, v in (("run_dir", args.run_dir), ("dataset", args.dataset), ("note", args.note)) if v}
                if tr:
                    spec["training"] = tr
                r = artifacts.register_weights(con, args.name, spec, args.about)
                print(f"{r['name']}  ({'new' if r['new'] else 'already registered'}; {r['bytes'] / 1e6:.0f} MB)")
            elif args.sub in ("push", "pull"):
                from . import weights_store
                repo = Path(args.repo or cfg.get("dev", {}).get("repo") or (project_root(cwd) or cwd))
                pcfg = dev.project_cfg(repo)
                if args.sub == "pull":
                    for r in weights_store.pull(pcfg, args.to, args.name):
                        print(f"  {r['name']:<34} {r['files']} files {r['bytes'] / 1e6:>7.0f} MB -> {r['dir']}")
                    return 0
                r = weights_store.push(con, pcfg, names=args.name)
                if not r["store"]:
                    print(r["skipped"]); return 1
                for u in r["uploaded"]:
                    print(f"  uploaded {u['name']:<34} {u['files']} files {u['bytes'] / 1e6:>7.0f} MB")
                for f in r["failed"]:
                    print(f"  FAILED   {f}")
                print(f"{r['store']}: {len(r['uploaded'])} uploaded, {len(r['failed'])} failed"
                      + ("" if r["uploaded"] or r["failed"] else " (everything already up)"))
                return 1 if r["failed"] else 0
            elif args.sub == "check":
                repo = Path(args.repo or cfg.get("dev", {}).get("repo") or (project_root(cwd) or cwd))
                res = artifacts.check_weights(con, dev.project_cfg(repo))
                for n, ok, d in res:
                    print(f"  {'ok  ' if ok else 'FAIL'} {n:<24} {d}")
                return 0 if all(ok for _, ok, _ in res) else 1
            else:
                for a in artifacts.list_(con, "weights"):
                    body = json.loads(artifacts.get(con, a["name"])["body"])
                    tr = body.get("training", {})
                    m = tr.get("metrics", {})
                    key = next((k for k in ("metrics/mAP50(B)", "accuracy", "f1", "f1_text", "val_acc") if k in m), None)
                    print(f"{a['name']:<34} {a['status']:<10} {body['bytes'] / 1e6:>7.0f} MB  {tr.get('framework', '-'):<12}"
                          f" {key + '=' + str(m[key]) if key else ''}  {a['about'] or ''}")
            return 0
        if args.cmd in ("artifact", "workflow"):
            repo = Path(getattr(args, "repo", None) or cfg.get("dev", {}).get("repo") or (project_root(cwd) or cwd))
            if args.cmd == "workflow":
                if args.sub == "freeze":
                    r = artifacts.freeze_workflow(con, repo, dev.project_cfg(repo), args.name)
                    print(f"{r['name']}" + ("" if r["new"] else "  (unchanged: same version)"))
                    for s in r["stages"]:
                        print(f"  {s['name']:<12} {s['module_version'] or '-':<36} {' '.join(s['prompts'] + s['models'])}{'  paid' if s['paid'] else ''}")
                        if s.get('weights'): print(f"  {'':<12} {'':<36} {' '.join(w.removeprefix('weights-') for w in s['weights'])}")
                else:
                    for s in artifacts.workflow_stages(con, args.name):
                        print(f"  {s['name']:<12} {s['module_version'] or '-':<36} {' '.join(s['prompts'] + s['models'])}{'  paid' if s['paid'] else ''}")
                        if s.get('weights'): print(f"  {'':<12} {'':<36} {' '.join(w.removeprefix('weights-') for w in s['weights'])}")
                return 0
            if args.sub == "scan":
                r = artifacts.scan(con, repo, dev.project_cfg(repo), None)
                for k, v in sorted(r.items()):
                    print(f"{k:<24} {v}")
            elif args.sub == "list":
                for a in artifacts.list_(con, args.kind):
                    print(f"{a['name']:<36} {a['status']:<10} {(a['about'] or '')[:50]:<50} {a['source'] or ''}")
            elif args.sub == "show":
                a = artifacts.get(con, args.name); pin = artifacts.pinned_in(con, args.name)
                print(f"{a['name']}  [{a['status']}]  {a['about'] or ''}\n  source {a['source']}  sha {a['sha'][:12]}  created {a['created'][:16]}")
                print(f"  pinned in module versions: {pin['module_versions'] or '-'}; workflows: {pin['workflows'] or '-'}")
                body = a["body"] if a["kind"] == "prompt" else json.dumps(json.loads(a["body"]), indent=1, ensure_ascii=False)
                print("  ---\n" + "\n".join("  " + l for l in body.splitlines()[:80]))
            elif args.sub == "diff":
                print(artifacts.diff(con, args.a, args.b) or "(identical)")
            else:
                artifacts.set_status(con, args.name, args.status, args.why); print("ok")
            return 0
        if args.cmd == "paths":
            from . import paths
            if args.sub == "resolve":
                r = paths.resolve(args.path)
                print(r if r != args.path else f"{r}  (unchanged{'' if os.path.exists(r) else '; not found'})"); return 0
            lost = paths.check(con)
            for x in lost:
                print(f"  {x['what']:<48} {x['path']}")
            print(f"{len(lost)} recorded path(s) in use that cannot be found" if lost else "every recorded path in use is found")
            return 1 if lost else 0
        if args.cmd == "changes":
            from . import knowledge
            import datetime as _dt
            m = re.fullmatch(r"(\d+)([hd])", args.since)
            if not m:
                raise ReinsError("--since: like 2h or 3d")
            since = (_dt.datetime.now() - _dt.timedelta(hours=int(m.group(1)) * (24 if m.group(2) == "d" else 1))).isoformat(timespec="seconds")
            knowledge.ensure(con)
            q, a = "SELECT * FROM change WHERE at>?", [since]
            if args.subject:
                q += " AND subject=?"; a.append(args.subject)
            for r in con.execute(q + " ORDER BY id", a):
                print(f"{r['at'][5:16]}  {r['subject']:<26} {r['kind']:<16} {(r['detail'] or '')[:100]}  ({str(r['session'] or '')[:8]})")
            return 0
        if args.cmd in ("service", "note", "brief"):
            from . import knowledge
            if args.cmd == "brief":
                print(knowledge.brief(con, args.subject)); return 0
            if args.cmd == "note":
                if args.sub == "add":
                    print(f"note #{knowledge.note_add(con, args.subject, args.text, args.why)} on {args.subject}")
                elif args.sub == "retire":
                    knowledge.note_retire(con, args.id, args.why); print(f"note #{args.id} retired")
                else:
                    for n in knowledge.notes(con, args.subject, args.all):
                        print(f"#{n['id']:<4} {n['at'][:10]} {n['subject']:<20} {n['text']}" + ("" if n["status"] == "active" else f"  [retired: {n['retired_why']}]"))
                return 0
            if args.sub == "adopt":
                r = knowledge.adopt(con, args.port, args.name, args.about, args.data, args.built_by, args.module)
                print(f"service {r['name']} :{r['port']} registered; module {r['module'] or '-'}; code {r['code_ref']}; data {', '.join(r['data']) or '-'}")
            elif args.sub == "event":
                knowledge.service_event(con, args.name, args.detail); print(f"{args.name}: recorded")
            elif args.sub == "retire":
                knowledge.retire(con, args.name, args.why); print(f"{args.name}: retired")
            else:
                d = knowledge.discover(con)
                for s_ in knowledge.services(con, args.all):
                    print(f"{s_['name']:<26} :{s_['port']:<5} {s_['status']:<7} {s_['module'] or '-':<12} {s_['about'][:70]}")
                    print(f"{'':<34}code {s_['code_ref']}")
                for u in d["unregistered"]:
                    print(f"{'(unregistered)':<26} :{u['port']:<5} {'live':<7} {u['module'] or '-':<12} {u['cmd'][:70]}")
                    print(f"{'':<34}code {u['code_ref']}; unit {u['unit'] or '-'}")
            return 0
        if args.cmd == "issue":
            S = {"open": "待修", "in_progress": "修复中", "fixed": "已修复，待确认", "verified": "已确认", "closed": "已关闭"}
            if args.sub == "open":
                i = issues.open_(con, args.batch, [c for c in args.cases.split(",") if c], args.symptom, args.stage,
                                 module=args.module, service=args.service)
                print(f"issue #{i} opened on {args.batch or args.module or args.service}")
            elif args.sub == "dispatch":
                from . import loop
                print(loop.dispatch(con, args.id))
            elif args.sub == "from-review":
                ids = issues.from_review(con, args.batch, args.stage)
                print(f"{len(ids)} issue(s) opened: {ids}" if ids else "no uncovered wrong verdicts")
            elif args.sub == "list":
                for i in issues.list_(con, args.all, args.batch):
                    print(f"#{i['id']:<4} {S[i['status']]:<10} {i['batch_id']}  {len(i['cases'])} cases  {i['symptom'][:70]}"
                          + (f"  -> {i['version']}" if i["version"] else ""))
            elif args.sub == "show":
                i = issues.show(con, args.id)
                print(f"#{i['id']} {S[i['status']]}  {i['batch_id']} stage {i['stage'] or '-'}\n  {i['symptom']}\n  cases: {', '.join(i['cases'])}"
                      f"\n  version: {i['version'] or '-'}")
                for e in i["events"]:
                    print(f"    {e['at'][:16]}  {e['event']:<9} {(e['detail'] or '')[:100]}")
            elif args.sub == "note":
                issues.note(con, args.id, args.text); print("noted")
            elif args.sub == "verify":
                issues.verify(con, args.id, args.by, args.note); print(f"issue #{args.id} verified")
            else:
                issues.close(con, args.id, args.why); print(f"issue #{args.id} closed")
            return 0
        if args.cmd == "notify":
            if args.sub == "list":
                for n in notify.pending(con):
                    print(f"#{n['id']} {n['at']} [{n['level']}] {n['title']}\n     {n['body'] or ''}")
            else:
                notify.ack(con, args.ids); print("acked")
            return 0
        return 0
    except ReinsError as e:
        print(f"reins: {e}", file=sys.stderr)
        return 2


def _module(con, args, cfg) -> int:
    if args.sub == "add":
        modules.add(con, args.name, _project(args, cfg), args.about); print(f"module {args.name} added")
    elif args.sub == "new":
        print(modules.new(con, args.module, args.suffix, args.about, Path.cwd(), _pins(args.pin)))
    elif args.sub == "release":
        modules.release(con, args.version, args.gate); print(f"{args.version} released")
    elif args.sub == "retire":
        modules.retire(con, args.version, args.why); print(f"{args.version} retired")
    elif args.sub == "note":
        modules.note(con, args.version, args.event, args.detail)
    elif args.sub == "describe":
        if names.MODULE_VERSION.match(args.name):
            old = modules.describe(con, args.name, args.about)
        else:
            old = modules.describe_module(con, args.name, args.about)
        print(f"{args.name}: {args.about}\n  (was: {old})")
    elif args.sub == "move":
        old = modules.move(con, args.name, args.project, args.why)
        print(f"module {args.name}: project {old} -> {args.project}")
    elif args.sub == "status":
        st = modules.status(con, args.module)
        p = st["production"]
        print(f"{args.module}: production = {p['version'] if p else 'none released'}")
        for c in st["candidates"]:
            print(f"  candidate {c['version']}  {c['branch'] or '-'}  session={c['session'] or '-'}  {c['about']}")
    elif args.sub == "list":
        for r in con.execute("SELECT v.version, v.status, m.project, v.about FROM module_version v"
                             " JOIN module m ON m.name = v.module ORDER BY v.module, v.day, v.seq"):
            print(f"{r['version']:<34} {r['status']:<10} {r['about']}")
    return 0


def _dev(con, args, cfg, cwd) -> int:
    repo = Path(getattr(args, "repo", None) or cfg.get("dev", {}).get("repo") or (project_root(cwd) or cwd))
    if args.sub == "start":
        r = dev.start(con, repo, args.module, args.suffix, args.about, args.from_batch,
                      [c for c in (args.cases or "").split(",") if c], args.files.split() if args.files else None,
                      args.overlap_ok, args.issue, args.line, args.base)
        for w in r["warnings"]:
            print(f"WARNING {w}", file=sys.stderr)
        print(f"{r['version']}\n  cd {r['worktree']}      # branch {r['branch']}")
        if r["pilot_cases"]:
            print(f"  pilot cases: {', '.join(r['pilot_cases'])}")
    elif args.sub == "finish":
        if getattr(args, "about", None):
            modules.note(con, args.version, "note", args.about[:500])
        r = dev.finish(con, args.version, args.skip_tier, args.why)
        print(f"{r['version']} released; {r.get('into', 'main')} {r['main']}\n  {r['evidence']}")
    elif args.sub == "abandon":
        dev.abandon(con, args.version, args.why); print("abandoned")
    elif args.sub == "adopt":
        r = dev.adopt(con, args.worktree, args.module, args.suffix, args.about,
                      args.files.split() if args.files else None, args.overlap_ok)
        print(f"{r['version']} -> {r['worktree']} (held by this session)")
    elif args.sub == "adopt-release":
        r = dev.adopt_release(con, repo, args.tag, args.note); print(f"{r['name']} ({r['commit']}) -> {r['worktree']}")
    elif args.sub == "release":
        r = dev.release(con, repo, args.note, args.line)
        print(f"{r['name']} -> {r['worktree']} (read-only)\n  contains: {', '.join(r['versions']) or 'no released module versions'}")
        if r["pushed"].get("remote"):
            print(f"  pushed to {r['pushed']['remote']}: " + ("ok" if r["pushed"]["ok"] else f"FAILED {r['pushed']['error']}"))
        if r.get("post_release"):
            pr = r["post_release"]
            print(f"  post-release ({pr['cmd']}): " + ("ok" if pr["ok"] else f"FAILED -- {pr['tail'][-300:]}"))
    elif args.sub == "sync":
        r = dev.sync(con, repo)
        if not r.get("remote"):
            print(r["skipped"]); return 1
        print(f"main {r['main']} + {r['tags']} release tags -> {r['remote']}: " + ("ok" if r["ok"] else f"FAILED {r['error']}"))
        return 0 if r["ok"] else 1
    elif args.sub == "show":
        if names.MODULE_VERSION.match(args.name):
            v = modules.get(con, args.name)
            print(f"{v['version']}  [{v['status']}]  {v['about']}\n  branch {v['branch'] or '-'}  commit {(v['commit_sha'] or '-')[:9]}")
            for e in con.execute("SELECT at, event, detail FROM module_event WHERE version=? ORDER BY id", (v["version"],)):
                print(f"    {e['at'][:16]}  {e['event']:<10} {(e['detail'] or '')[:100]}")
        else:
            st = modules.status(con, args.name)
            print(f"{args.name}: production {st['production']['version'] if st['production'] else '-'}; "
                  f"candidates {[c['version'] for c in st['candidates']] or '-'}")
        print(sessions.format_index(sessions.index_for_module(con, args.name)))
    elif args.sub == "list":
        d = dev.list_(con, args.project or cfg.get("project"))
        print("candidates:")
        for c in d["candidates"]:
            print(f"  {c['version']:<45} {c['branch'] or '-':<40} session {(c['session'] or '-')[:8]}  {c['about']}")
        print("released:")
        for c in d["released"]:
            print(f"  {c['version']:<45} {c['created'][:10]}  {c['about']}")
        print("releases:")
        for r in d["releases"]:
            print(f"  {r['name']:<40} {r['created'][:16]}  {r['worktree']}")
    return 0


def _batch(con, args, cfg) -> int:
    if args.sub == "open":
        bid = batches.open_(con, project=_project(args, cfg), scope=_scope(args, cfg), type_=args.type,
                            purpose=args.purpose, case_file=Path(args.cases),
                            stages=[batches.parse_stage_spec(s) for s in args.stage], parent=args.parent,
                            release_name=args.release, aliases=args.alias,
                            case_pattern=cfg.get("case_id_pattern", names.DEFAULT_CASE_PATTERN),
                            case_key=args.case_column or _key(cfg),
                            work_dir=args.work_dir, spend_cap=args.cap, ruleset=args.ruleset, env_name=args.env,
                            config_files=args.config, input_files=args.input, workflow=args.workflow,
                            work_dir_patterns=cfg.get("run", {}).get("work_dirs"), adopt_dir=args.adopt_dir,
                            key_fields=_key_fields(args, cfg))
        probe = cfg.get("run", {}).get("probe")
        if probe:
            batches.set_probe(con, bid, probe)
        if args.time_budget:
            batches.set_time_budget(con, bid, args.time_budget)
        print(bid)
    elif args.sub == "adopt":
        st = []
        for s in args.stage:
            n, _, state = s.partition(":")
            if state not in ("planned", "running", "done", "skipped"):
                raise ReinsError(f"--stage {s!r}: NAME:planned|running|done|skipped")
            st.append((n, state))
        bid = batches.adopt(con, project=_project(args, cfg), scope=_scope(args, cfg), type_=args.type,
                            purpose=args.purpose, case_file=Path(args.cases), work_dir=args.work_dir, stages=st,
                            release_name=args.release, owner=args.owner, aliases=args.alias,
                            case_pattern=cfg.get("case_id_pattern", names.DEFAULT_CASE_PATTERN), note=args.note,
                            case_key=_key(cfg))
        print(bid)
    elif args.sub == "abandon":
        todo = list(args.batches)
        if args.stale is not None:
            found = batches.stale(con, args.stale, args.btype)
            for f in found:
                print(f"  {f['batch_id']:<46} {f['type']:<10} {f['status']:<7} idle {f['idle_h'] or 0:6.1f} h  {f['reason'][:50]}")
            if not args.yes:
                print(f"{len(found)} batches idle >= {args.stale:g} h; nothing changed. Add --yes to abandon them.")
                return 0
            todo += [f["batch_id"] for f in found]
        if not todo:
            raise ReinsError("name batches, or --stale HOURS")
        done, refused = 0, []
        for bid in todo:
            try:
                batches.abandon(con, bid, args.why, args.stale or 24); done += 1
            except ReinsError as e:
                refused.append(f"{bid}: {e}")
        print(f"abandoned {done}" + (f"; refused {len(refused)}:" if refused else ""))
        for r in refused:
            print(f"  {r}")
    elif args.sub == "probe":
        batches.set_probe(con, args.batch, args.cmd); print("probe set")
    elif args.sub == "skip-cases":
        n = batches.skip_cases(con, args.batch, args.stage, names.read_case_set(Path(args.file), _key(cfg)), args.why); print(f"{n} cases skipped")
    elif args.sub == "approve":
        batches.approve_spend(con, args.batch, args.cap, args.by); print(f"{args.batch} cap ${args.cap:.2f}")
    elif args.sub == "stage-start":
        # a stage that declares resources waits here for its claim (a self-staged command is calling, so it waits too)
        live = runner.live_processes(con, args.batch)
        b = batches.get(con, args.batch)
        resources.admit_stage(con, args.batch, args.stage, resources.project_rules(Path.cwd(), b["project"]),
                              live[0]["pgid"] if live else None)
        try:
            warnings = batches.stage_start(con, args.batch, args.stage, args.module_version, args.output, args.log)
        except ReinsError:
            resources.release_stage(con, args.batch, args.stage)
            raise
        for w in warnings:
            print(f"WARNING {w}", file=sys.stderr)
    elif args.sub == "mark":
        if args.file:
            rows = batches.read_marks(Path(args.file), batches.batch_case_column(con, args.batch) or _key(cfg))
        elif args.case and args.status:
            rows = [(args.case, args.status, args.reason)]
        else:
            raise ReinsError("mark needs --file TSV or CASE_ID STATUS [REASON]")
        print(f"{batches.mark(con, args.batch, args.stage, rows)} events recorded")
    elif args.sub == "lineage":
        from . import lineage
        if args.backfill:
            print(f"{lineage.backfill(con)} batch(es) linked to the earlier run they repeat, split or extend")
        elif args.batch:
            b = batches.get(con, args.batch)
            chain = [b]
            while chain[-1]["parent"]:
                chain.append(batches.get(con, chain[-1]["parent"]))
            for x in chain:
                ev = con.execute("SELECT detail FROM batch_event WHERE batch_id=? AND event='lineage'", (x["batch_id"],)).fetchone()
                print(f"{x['batch_id']:<44} {x['status']:<7} {x['n_cases']:>6}  {ev[0] if ev else '(first run)'}")
        else:
            raise ReinsError("reins batch lineage BATCH | --backfill")
    elif args.sub == "stage-end":
        if getattr(args, "why", None):
            with tx(con):
                batches._event(con, args.batch, "note", f"{args.stage}: {args.why}"[:500])
        try:
            led = batches.stage_end(con, args.batch, args.stage, batches.read_checks(args.checks) if args.checks else None)
        finally:
            resources.release_stage(con, args.batch, args.stage)
        print(f"{args.stage} {led['status']}: {led['done']} done, {led['skipped']} skipped, {led['failed']} failed")
        if led.get("without_input"):
            print(f"WARNING {len(led['without_input'])} cases done in {args.stage} were skipped or failed earlier "
                  f"(first: {', '.join(led['without_input'][:5])})", file=sys.stderr)
        if led["failed_checks"]:
            for c in led["failed_checks"]:
                print(f"FAILED check {c['check']}: {c['detail']}", file=sys.stderr)
            print(f"stage {args.stage} is failed, not done; fill the gap and start it again", file=sys.stderr)
            return 1
    elif args.sub == "skip-stage":
        batches.skip_stage(con, args.batch, args.stage, args.why)
    elif args.sub in ("pause", "resume", "fail"):
        batches.set_status(con, args.batch, {"pause": "paused", "resume": "running", "fail": "failed"}[args.sub], args.why)
    elif args.sub == "close":
        batches.close(con, args.batch); print(f"{args.batch} closed")
    elif args.sub == "status":
        st = batches.status(con, args.batch)
        if args.json:
            print(json.dumps({**st, "sessions": sessions.index_for_batch(con, args.batch)}, ensure_ascii=False, indent=1))
        else:
            _print_status(st)
            print(sessions.format_index(sessions.index_for_batch(con, args.batch)))
    elif args.sub == "list":
        q = "SELECT * FROM batch" + (" WHERE status NOT IN ('closed', 'failed', 'done')" if args.live else "") + " ORDER BY created DESC"
        for r in con.execute(q):
            print(f"{r['batch_id']:<50} {r['status']:<8} {r['n_cases']:>6}  {r['purpose']}")
    return 0


def _key_fields(args, cfg) -> list[str] | None:
    """--key-fields, else the project's case_key_fields (reins.toml); None = the case is its one id column."""
    if getattr(args, "key_fields", None):
        return [f.strip() for f in args.key_fields.split(",") if f.strip()]
    v = cfg.get("case_key_fields")
    return list(v) if v else None


def _case(con, args) -> int:
    members = [r[0] for r in con.execute("SELECT batch_id FROM batch_case WHERE case_id=? ORDER BY batch_id", (args.case_id,))]
    if not members:
        print(f"{args.case_id}: in no registered batch"); return 1
    print(f"{args.case_id}: in {len(members)} batches: {', '.join(members)}")
    for m in members:                                    # the case's key of several columns, where its batch has one
        k = batches.case_key_of(con, m, args.case_id)
        if k:
            print(f"  {m}: " + ", ".join(f"{f} {v!r}" for f, v in k.items()))
    if args.provenance:
        for m in members:
            print(json.dumps(batches.provenance(con, m), ensure_ascii=False, indent=1))
        return 0
    for e in batches.case_history(con, args.case_id):
        print(f"  {e['at']}  {e['batch_id']}  {e['stage']:<18} {e['status']:<8} {e['reason'] or ''}  {e['module_version'] or ''}")
    return 0


def _measure(con, args, cfg, cwd) -> int:
    if args.cmd == "bench":
        if args.sub == "init":
            r = bench.init(con, args.name, _project(args, cfg), args.cases, args.about, args.holdout_fraction, args.seed,
                           cfg.get("case_id_pattern", names.DEFAULT_CASE_PATTERN), unit=args.unit)
            print(f"{r['name']} v1 at {r['path']}  dev={r['n_dev']} holdout={r['n_holdout']}")
        elif args.sub == "adopt":
            r = bench.adopt(con, args.name, args.version, _project(args, cfg), args.path, args.cases, args.holdout_fraction, args.seed, args.about)
            print(f"{r['name']} v{r['version']} adopted (frozen): {r['files']} files, {r['n_cases']} cases")
        elif args.sub == "add-stage":
            print(f"{bench.add_stage(con, args.name, args.stage, args.src, args.module_version)} files added")
        elif args.sub == "add-input":
            print(f"{bench.add_input(con, args.name, args.src)} files added")
        elif args.sub == "label":
            r = bench.label(con, args.name, args.file, _key(cfg)); print(f"labelset {r['labelset']}: +{r['added']} {r['by_source']}")
        elif args.sub == "freeze":
            r = bench.freeze(con, args.name, args.changelog); print(f"{r['name']} v{r['version']} frozen: {r['files']} files, manifest {r['manifest_sha'][:12]}")
        elif args.sub == "bump":
            r = bench.bump(con, args.name, args.changelog)
            print(f"{r['name']} v{r['version']} open at {r['path']}: {r['files']} files (hardlinks), "
                  f"{r['symlinks']} symlinks (same targets)")
            if r["reprotected"]:
                print(f"  {r['reprotected']} files of v{r['version'] - 1} were writable; made read-only (shared inodes)")
            for p in r["dangling_symlinks"]:
                print(f"WARNING symlink {p} does not resolve", file=sys.stderr)
            print("  to change a file in this version: unlink it, then write a new one (writing in place through "
                  "the hardlink changes the frozen version)")
        elif args.sub == "verify":
            r = bench.verify(con, args.name, args.version)
            print("ok" if r["ok"] else f"MISMATCH changed={r['changed'][:5]} missing={r['missing'][:5]} extra={r['extra'][:5]}")
            return 0 if r["ok"] else 1
        elif args.sub == "holdout":
            bench.holdout(con, args.name, args.why, args.tuned); print("recorded" + (" (holdout now compromised)" if args.tuned else ""))
        elif args.sub == "changed":
            r = bench.changed(con, args.name, args.stage, args.dir, args.version, args.frozen, args.ignore)
            if args.json:
                args.json.write_text(json.dumps(r, indent=1))
            print(f"{r['benchmark']} {r['stage']}: changed {len(r['changed'])}, new {len(r['new'])}, same {len(r['same'])},"
                  f" missing {len(r['missing'])}")
            for c in r["changed"] + r["new"]:
                print(c)
        elif args.sub == "add-cases":
            if bool(args.cases) == bool(args.issue):
                raise ReinsError("give --cases FILE or --issue N")
            if args.issue:
                from . import issues
                row = issues.get(con, args.issue)
                ids, src = json.loads(row["cases"]), f"issue #{args.issue}"
            else:
                from . import names as _n
                ids, src = _n.read_case_set(args.cases), str(args.cases)
            r = bench.add_cases(con, args.name, ids, args.split, args.why, src)
            print(f"+{r['added']} {args.split} cases ({r['already']} already in)")
        else:
            for b in bench.list_(con):
                print(f"{b['name']:<32} v{b['version']:<3} {b['status']:<7} cases={b['n_cases']} dev={b['n_dev']} holdout={b['n_holdout']}"
                      f" labelset={b['labelset']}{'  HOLDOUT COMPROMISED' if b['holdout_compromised'] else ''}  {b['path']}")
    elif args.cmd == "find":
        from . import find as _find
        d = _find.find(con, args.id)
        print(json.dumps(d, ensure_ascii=False, indent=1, default=str) if args.json else _find.text(d))
        return 0
    elif args.cmd == "take":
        from .store import session as this_session
        r = sessions.take(con, this_session(), args.batch, args.why)
        print(f"{r['batch']}: now this session's (was {str(r['from'])[:8]}; told)")
        return 0
    elif args.cmd == "quality":
        from . import quality
        qs = quality.refresh(con, args.project) if args.refresh else quality.latest(con, args.project)
        if args.json:
            print(json.dumps(qs, ensure_ascii=False, indent=1)); return 0
        if not qs:
            print("no quality computed yet: reins quality --refresh"); return 0
        for q in qs:
            print(f"{q['project']}  ({q['verdicts']} verdicts, {q['unattributed']} on work done before reins; {q['at'][:16]})")
            print(f"  {'release':16s} {'batches':>7s} {'cases':>7s} {'auto':>6s} {'checked':>8s} {'missed':>7s} {'miss rate':>9s} {'to person: wrong':>17s}")
            for r in q["releases"]:
                mr = (f"{100 * r['miss_rate']:.1f}%" + ("*" if r.get("low_n") else "")) if r["miss_rate"] is not None else "-"
                au = f"{100 * r['auto_share']:.0f}%" if r["auto_share"] is not None else "-"
                fp = f"{r['wrong_human']}/{r['checked_human']}" if r["checked_human"] else "-"
                print(f"  {r['release']:16s} {r['batches']:7d} {r['cases']:7d} {au:>6s} {r['checked_auto']:8d} {r['wrong_auto']:7d} {mr:>9s} {fp:>17s}")
            print(f"  * fewer than {quality.MIN_N} auto-passed cases checked: too few to compare")
        return 0
    elif args.cmd == "check":
        from . import invariants
        items = invariants.run(con, args.only)
        if args.json:
            print(json.dumps(items, ensure_ascii=False, indent=1))
        else:
            by: dict[str, list] = {}
            for i in items:
                by.setdefault(i["check"], []).append(i)
            print(f"{len(items)} state error(s)" + ("" if items else ": the registry agrees with itself"))
            for name, xs in by.items():
                print(f"\n{name} ({len(xs)})")
                for i in xs[:40]:
                    print(f"  {i['batch'] or '-'}  {i['detail']}")
                if len(xs) > 40:
                    print(f"  ... {len(xs) - 40} more (--json for all)")
        return 1 if items else 0
    elif args.cmd == "threshold":
        if args.sub == "set":
            r = bench.set_threshold(con, args.module, args.name, args.value, args.n, args.split, args.benchmark, args.by, args.note)
            print(f"{r['module']}.{r['name']} = {r['value']} (n={r['n']}{', LOW N: re-validate on the next scope' if r['low_n'] else ''})")
        else:
            for t in bench.thresholds(con, args.module):
                print(f"{t['module']}.{t['name']:<28} = {t['value']:<10} n={t['n']:<5} {t['split']:<7} {t['benchmark'] or '-':<30}"
                      f"{' LOW_N' if t['low_n'] else ''}  {t['at'][:10]}")
    elif args.cmd == "env":
        if args.sub == "snapshot":
            r = envs.snapshot(con, args.name, args.python, args.asset)
            print(f"{r['name']}  ({'new' if r['new'] else 'unchanged'}; {r['packages']} packages, {r['assets']} assets)")
        elif args.sub == "check":
            r = envs.check(con, args.name, args.python, args.asset)
            print(f"against {r['against']}: " + ("same" if r["same"] else json.dumps(r["diff"], indent=1)[:2000]))
            return 0 if r["same"] else 1
        else:
            for e in envs.list_(con):
                print(f"{e['name']:<30} {e['sha'][:12]}  {e['created']}")
    elif args.cmd == "page":
        from . import qa_page
        from .store import config as _config
        port = _config()["board_port"]
        if args.sub == "build":
            r = qa_page.build(con, args.batch, args.cards, args.name, args.title, args.reviewer, os.environ.get("REINS_SESSION", ""))
            print(f"{r['cards']} cards -> {r['dir']}" + (f" ({r['missing_images']} images missing)" if r["missing_images"] else ""))
            print(f"  open: http://127.0.0.1:{port}{r['url']}   (marks are saved to reins as they are made: reins page marks {args.batch} {args.name})")
        elif args.sub == "marks":
            if args.json:
                print(json.dumps(qa_page.marks(con, args.batch, args.name), ensure_ascii=False, indent=1))
            else:
                print(qa_page.text(con, args.batch, args.name, args.all))
        else:
            for p in qa_page.list_(con, args.batch):
                m = len(qa_page.marks(con, p["batch_id"], p["name"]))
                print(f"{p['created'][:16]}  {p['batch_id']}  {p['name']}  {m}/{p['n_cards']} marked  http://127.0.0.1:{port}/pages/{p['batch_id']}/{p['name']}/")
    elif args.cmd == "review":
        tax = review.taxonomy(__import__("reins.projects").projects.side_file(project_root(cwd) or cwd, "review.toml"))
        if args.sub == "assign":
            n = review.assign(con, args.batch, args.reviewer, [c for c in args.cases.split(",") if c], args.queue, args.round, args.by)
            print(f"{n} cases appended to {args.reviewer}'s list")
        elif args.sub == "verdict":
            review.record(con, args.batch, [{"case_id": args.case, "target": args.target, "reviewer": args.reviewer,
                                             "action": "verdict", "verdict": args.verdict, "error_type": args.error_type,
                                             "note": args.note}], tax)
            print("recorded")
        elif args.sub == "import":
            print(f"{review.record(con, args.batch, review.read_events(args.file), tax, _key(cfg))} events recorded")
        elif args.sub == "calibration":
            print(json.dumps(review.calibration(con, args.batch), ensure_ascii=False, indent=1))
        elif args.sub == "candidates":
            c = review.candidates(con, args.batch)
            text = "\n".join(json.dumps(x, ensure_ascii=False) for x in c) + ("\n" if c else "")
            if args.out:
                args.out.write_text(text); print(f"{len(c)} candidate labels -> {args.out} (reins bench label after a person confirms)")
            else:
                print(text, end="")
    elif args.cmd == "accept":
        if args.sub == "sample":
            r = accept.sample(con, args.batch, args.lanes, args.n, args.seed, args.from_lane, args.ideal, args.max, key=_key(cfg))
            print(f"acceptance #{r['acceptance_id']}: {r['n']} of {r['pool']} {args.from_lane} cases, seed {r['seed']} {r['note']}")
        elif args.sub == "grade":
            print(f"{accept.grade(con, args.batch, accept.read_grades(Path(args.file), _key(cfg)))} grades recorded")
        elif args.sub == "check":
            r = accept.check(con, args.batch, args.lanes, key=_key(cfg)); print(f"{len(r['stale'])} of {r['n']} sampled cases changed lane: {r['stale'][:10]}")
            return 1 if r["stale"] else 0
        elif args.sub == "decide":
            r = accept.decide(con, args.batch, args.by, args.note, args.lanes, key=_key(cfg))
            print(f"{r['decision'].upper()}  F={r['F']} A={r['A']} P={r['P']} of {r['graded']} (ideal {r['budget_ideal']}, max {r['budget_max']})")
            print(f"  registry line: {r['registry_line']}")
        else:
            print(json.dumps(accept.show(con, args.batch), ensure_ascii=False, indent=1))
    elif args.cmd == "preflight":
        r = preflight.run(con, args.batch, args.project_root or project_root(cwd))
        for c in r["checks"]:
            print(f"  {'ok  ' if c['ok'] else 'FAIL'} {c['name']:<24} {c['detail']}")
        print("preflight PASS" if r["ok"] else "preflight FAIL"); return 0 if r["ok"] else 1
    elif args.cmd == "deliver":
        kw = dict(key=args.key or _key(cfg), forbid_scripts=(cfg.get("deliver") or {}).get("forbid_scripts"), sheets_expected=args.sheets.split(",") if args.sheets else None,
                  required=args.required.split(",") if args.required else None, allow_missing=args.allow_missing)
        if args.sub == "check":
            r = deliver.check(con, args.file, args.batch, **kw)
            for p in r["problems"]:
                print(f"  {p}")
            print(f"{'ok' if r['ok'] else str(len(r['problems'])) + ' problems'}: {r['n_rows']} rows, sheets {r['sheets']}, digest {r['data_digest'][:12]}")
            return 0 if r["ok"] else 1
        r = deliver.register(con, args.file, args.batch, **kw)
        print(f"v{r['version']} -> {r['path']}  (read-only; manifest alongside)")
    return 0
