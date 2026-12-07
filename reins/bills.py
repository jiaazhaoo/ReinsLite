"""Provider bills pulled into spend_import, one day at a time, replacing what an earlier pull wrote for that day.

    reins spend pull                     # today so far + the last [bills] days complete days (default 3), every provider
    reins spend pull --provider runpod --since 2026-11-01 [--until 2026-12-01]

What the gateway does not see is paid somewhere else: GPU pods, cloud servers, the web site. Each provider's own bill is
read with a read-only credential named in $REINS_HOME/config.toml:

    [bills]
    project = "infrastructure"          # spend_import.project of the pulled rows
    days = 3                             # a plain pull re-reads this many complete days (bills settle late) and today
    runpod_key = "/path/to/key"          # RunPod API key with Billing Read (+ Pods Read for pod names)
    aws_profile = "name"                 # an AWS CLI profile allowed ce:GetCostAndUsage (one call per pull, $0.01)
    aws_cli = "/path/to/aws"             # optional; else `aws` on PATH, else ~/.local/bin/aws (a service PATH may lack it)
    cloudflare_token = "/path/to/token"  # Cloudflare API token with Billing Read

A pull writes one spend_import_file per provider and day (source "pull:<provider>"); pulling that day again removes
those rows first, so a corrected bill replaces the old figure instead of adding to it. Today is pulled too (the timer runs
every 3 hours): its figure is what the provider has billed so far and grows until the day is complete. A kind of charge (pods, volumes, ...)
some other import already holds for that provider and day (a hand import of older history) is left to it. Amounts are what the provider reports
(priced = provider). RunPod pods are linked to the batch whose records name the pod, when one does.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .store import ReinsError, config, now, tx

PROVIDERS = ("runpod", "aws", "cloudflare")
RUNPOD = "https://v2-rest.runpod.io/v2"
CLOUDFLARE = "https://api.cloudflare.com/client/v4"


def settings() -> dict:
    return {"project": "infrastructure", "days": 3, **(config().get("bills") or {})}


def configured(s: dict | None = None) -> list[str]:
    s = s or settings()
    need = {"runpod": "runpod_key", "aws": "aws_profile", "cloudflare": "cloudflare_token"}
    return [p for p in PROVIDERS if s.get(need[p])]


def _secret(path: str) -> str:
    p = Path(path).expanduser()
    if not p.is_file():
        raise ReinsError(f"bills: credential file {p} is missing")
    return p.read_text().strip()


def _get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "reins-bills/1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def _days(since: date, until: date) -> list[str]:
    return [(since + timedelta(d)).isoformat() for d in range((until - since).days)]


# ------------------------------------------------------------------ providers: rows {day, model, purpose, amount, note, pod?}
def _runpod(s: dict, since: date, until: date) -> list[dict]:
    key = _secret(s["runpod_key"])
    q = {"startTime": f"{since}T00:00:00Z", "endTime": f"{until}T00:00:00Z", "bucketSize": "day", "limit": 100}
    rows = []
    for kind, path, ident in (("pod", "billing/pods", "podId"), ("network-volume", "billing/networkvolumes", "networkVolumeId")):
        cursor = None
        while True:
            d = _get(f"{RUNPOD}/{path}?" + urllib.parse.urlencode({**q, **({"cursor": cursor} if cursor else {})}), key)
            for r in d.get("records") or []:
                amt = float(r.get("totalAmount") or 0)
                if amt:
                    rows.append({"day": r["startTime"][:10], "model": kind, "amount": amt, "pod": r.get(ident) if kind == "pod" else None,
                                 "purpose": f"{'GPU pod' if kind == 'pod' else 'network volume'} {r.get(ident)}"})
            cursor = (d.get("pagination") or {}).get("nextCursor")
            if not cursor:
                break
    return rows


def aws_cli(s: dict) -> str:
    """The aws CLI: [bills] aws_cli, else on PATH, else ~/.local/bin/aws (pip --user installs it there; a systemd
    service PATH usually lacks that folder, which stopped every AWS pull from 2026-12-02 to 12-07)."""
    if s.get("aws_cli"):
        return str(Path(s["aws_cli"]).expanduser())
    found = shutil.which("aws") or next((str(p) for p in (Path.home() / ".local/bin/aws",) if p.is_file()), None)
    if not found:
        raise ReinsError("bills aws: no aws CLI on PATH or in ~/.local/bin; set [bills] aws_cli")
    return found


def _aws(s: dict, since: date, until: date) -> list[dict]:
    cmd = [aws_cli(s), "ce", "get-cost-and-usage", "--profile", s["aws_profile"], "--region", "us-east-1",
           "--time-period", f"Start={since},End={until}", "--granularity", "DAILY", "--metrics", "UnblendedCost",
           "--group-by", "Type=DIMENSION,Key=SERVICE", "Type=DIMENSION,Key=RECORD_TYPE", "--output", "json"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise ReinsError(f"bills aws: {r.stderr.strip()[-300:]}")
    rows = []
    for t in json.loads(r.stdout).get("ResultsByTime", []):
        for g in t.get("Groups", []):
            amt = float(g["Metrics"]["UnblendedCost"]["Amount"])
            if abs(amt) >= 0.000001:
                service, record = g["Keys"]
                rows.append({"day": t["TimePeriod"]["Start"], "model": record.lower(), "purpose": service, "amount": amt})
    return rows


def _cloudflare(s: dict, since: date, until: date) -> list[dict]:
    tok = _secret(s["cloudflare_token"])
    rows, page = [], 1
    while page < 50:
        d = _get(f"{CLOUDFLARE}/user/billing/history?" + urllib.parse.urlencode({"per_page": 50, "page": page,
                 "order": "occurred_at", "direction": "desc"}), tok)
        res = d.get("result") or []
        for r in res:
            day = (r.get("occurred_at") or "")[:10]
            if since.isoformat() <= day < until.isoformat() and r.get("amount"):
                rows.append({"day": day, "model": r.get("type") or "invoice", "amount": float(r["amount"]),
                             "purpose": (r.get("description") or "invoice").strip()[:120], "note": r.get("id")})
        if len(res) < 50 or min((r.get("occurred_at") or "9") for r in res)[:10] < since.isoformat():
            break
        page += 1
    return rows


FETCH = {"runpod": _runpod, "aws": _aws, "cloudflare": _cloudflare}


# ------------------------------------------------------------------ pod -> batch, from what the register already holds
def link_pod(con, pod: str, day: str) -> tuple[str, str]:
    """(batch_id, why) for a RunPod pod: a batch whose purpose or events name it, else the batch the session that
    started it worked on that day. ("", why) when no record names the pod."""
    like = f"%{pod}%"
    r = con.execute("SELECT batch_id FROM batch WHERE purpose LIKE ? ORDER BY created DESC LIMIT 1", (like,)).fetchone()
    if r:
        return r[0], "batch purpose names the pod"
    r = con.execute("SELECT batch_id FROM batch_event WHERE detail LIKE ? AND batch_id IS NOT NULL "
                    "ORDER BY at DESC LIMIT 1", (like,)).fetchone()
    if r:
        return r[0], "batch event names the pod"
    s = con.execute("SELECT session_id, at FROM session_event WHERE detail LIKE ? ORDER BY at LIMIT 1", (like,)).fetchone()
    if s:
        lo = (date.fromisoformat(day) - timedelta(1)).isoformat()
        hi = (date.fromisoformat(day) + timedelta(2)).isoformat()
        r = con.execute("SELECT batch_id, COUNT(*) n FROM session_event WHERE session_id=? AND batch_id IS NOT NULL "
                        "AND batch_id<>'' AND at>=? AND at<? GROUP BY 1 ORDER BY n DESC LIMIT 1", (s[0], lo, hi)).fetchone()
        if r:
            return r[0], f"session {s[0][:8]} started the pod and worked on this batch"
    return "", "no record names this pod"


# ------------------------------------------------------------------ write: replace one provider-day
def _covered_elsewhere(con, provider: str) -> set[tuple[str, str]]:
    """(day, kind of charge) pairs another import holds: a hand import of pods leaves that day's storage to the pull."""
    return {(r[0], r[1]) for r in con.execute(
        "SELECT DISTINCT i.day, i.model FROM spend_import i JOIN spend_import_file f USING (import_id) "
        "WHERE i.provider=? AND i.day IS NOT NULL AND f.source NOT LIKE 'pull:%'", (provider,))}


def replace_day(con, provider: str, day: str, rows: list[dict], project: str) -> float:
    """Remove what earlier pulls wrote for this provider and day, then write these rows (none = the day cost nothing)."""
    from .store import session as _session
    src = f"pull:{provider}"
    body = json.dumps([provider, day, rows], sort_keys=True, default=str)
    sha = hashlib.sha256(f"{src}|{day}|{now()}|{body}".encode()).hexdigest()
    total = round(sum(r["amount"] for r in rows), 6)
    with tx(con):
        old = [r[0] for r in con.execute(
            "SELECT DISTINCT i.import_id FROM spend_import i JOIN spend_import_file f USING (import_id) "
            "WHERE f.source=? AND i.provider=? AND i.day=?", (src, provider, day))]
        for oid in old:
            con.execute("DELETE FROM spend_import WHERE import_id=? AND provider=? AND day=?", (oid, provider, day))
            if not con.execute("SELECT 1 FROM spend_import WHERE import_id=?", (oid,)).fetchone():
                con.execute("DELETE FROM spend_import_file WHERE import_id=?", (oid,))
        if not rows:
            return 0.0
        con.execute("INSERT INTO spend_import_file VALUES (?,?,?,?,?,?,?,?)",
                    (sha, now(), project, f"{provider} bill {day}", src, len(rows), total, _session()))
        for r in rows:
            con.execute("INSERT INTO spend_import (import_id, project, day, provider, model, purpose, batch_label, calls,"
                        " tokens_in, tokens_out, amount, priced, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (sha, project, day, provider, r["model"], r["purpose"], r.get("batch") or None, None, None, None,
                         r["amount"], "provider", r.get("note") or None))
    return total


def pull(con, providers: list[str] | None = None, since: str | None = None, until: str | None = None,
         fetch: dict | None = None) -> list[dict]:
    """Pull [since, until) (default: the last [bills] days complete UTC days and today so far) for each provider; one result per
    provider: {provider, days, rows, usd, skipped (days another import covers), error}."""
    s = settings()
    today = datetime.now(timezone.utc).date()
    hi = date.fromisoformat(until) if until else today + timedelta(1)
    lo = date.fromisoformat(since) if since else today - timedelta(int(s["days"]))
    if lo >= hi:
        raise ReinsError(f"bills: empty window {lo} .. {hi}")
    fetch = fetch or FETCH
    out = []
    for p in providers or configured(s):
        if p not in FETCH:
            raise ReinsError(f"bills: unknown provider {p!r} (one of {', '.join(PROVIDERS)})")
        res = {"provider": p, "days": 0, "rows": 0, "usd": 0.0, "skipped": [], "error": None}
        try:
            rows = fetch[p](s, lo, hi)
        except Exception as e:                                  # one provider down never stops the others
            res["error"] = f"{type(e).__name__}: {e}"[:300]
            out.append(res)
            continue
        if p == "runpod":
            for r in rows:
                if r.get("pod"):
                    r["batch"], r["note"] = link_pod(con, r["pod"], r["day"])
        covered = _covered_elsewhere(con, p)
        for day in _days(lo, hi):
            kinds = {k for d, k in covered if d == day}
            got = [r for r in rows if r["day"] == day and r["model"] not in kinds]
            if kinds:
                res["skipped"].append(f"{day} ({', '.join(sorted(kinds))})")
            res["usd"] += replace_day(con, p, day, got, s["project"])
            res["days"] += 1
            res["rows"] += len(got)
        res["usd"] = round(res["usd"], 2)
        out.append(res)
    return out
