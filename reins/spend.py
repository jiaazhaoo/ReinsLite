"""C9 spend ledger: reserve before a paid call, settle after it. Caps are checked against reserved + settled, so
forty concurrent calls cannot overshoot the way counting-after-the-fact did ($7 cap -> $7.47)."""
from __future__ import annotations

import datetime as dt

from . import batches
from .store import ReinsError, config, now, tx

# USD per million tokens, used only when a provider that should report the charged cost did not and the model has no
# price: flagged 'default' and notified. A provider without reported costs never gets here: the gateway refuses a call
# to a model without a price (2026-10-10: deepseek-v4-flash at this default was booked $8.41 for $1.15 of calls, and
# the batch stopped at its cap $7 early)
DEFAULT_PRICE = (2.0, 12.0)


class CapReached(ReinsError):
    pass


def price(con, model: str) -> tuple[tuple[float, float], str]:
    row = con.execute("SELECT input_per_m, output_per_m FROM price WHERE model=? ORDER BY since DESC LIMIT 1",
                      (model,)).fetchone()
    return ((row[0], row[1]), "table") if row else (DEFAULT_PRICE, "default")


def terms(con, model: str) -> dict | None:
    """The newest price row of `model` with its billing terms: input_per_m, output_per_m, cached_input_per_m (input
    tokens the provider served from its own prompt cache; NULL = billed as other input), offpeak ("HH:MM-HH:MM" in
    UTC, may wrap midnight) and offpeak_factor (the share of the price charged in that window)."""
    row = con.execute("SELECT input_per_m, output_per_m, cached_input_per_m, offpeak, offpeak_factor FROM price"
                      " WHERE model=? ORDER BY since DESC LIMIT 1", (model,)).fetchone()
    return dict(row) if row else None


def cached_tokens(usage: dict) -> int:
    """Input tokens the provider billed at its cache-hit price: DeepSeek reports prompt_cache_hit_tokens, OpenAI-style
    answers prompt_tokens_details.cached_tokens."""
    v = usage.get("prompt_cache_hit_tokens")
    if v is None:
        v = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    return int(v or 0)


def in_window(at: str, window: str | None) -> bool:
    """Is local time `at` (ISO, as now() writes it) inside `window`, "HH:MM-HH:MM" in UTC (may wrap midnight)?"""
    if not window:
        return False
    t = dt.datetime.fromisoformat(at)
    t = (t if t.tzinfo else t.astimezone()).astimezone(dt.timezone.utc)
    m = t.hour * 60 + t.minute
    a, b = ((int(x.split(":")[0]) * 60 + int(x.split(":")[1])) for x in window.split("-"))
    return a <= m < b if a < b else (m >= a or m < b)


def call_cost(t: dict, tokens_in: int, tokens_out: int, cached: int = 0, at: str | None = None) -> float:
    """USD of one call under price terms `t` (see terms())."""
    cached = min(cached or 0, tokens_in or 0) if t.get("cached_input_per_m") is not None else 0
    usd = ((tokens_in or 0) - cached) * t["input_per_m"] / 1e6 + (tokens_out or 0) * t["output_per_m"] / 1e6
    usd += cached * (t.get("cached_input_per_m") or 0) / 1e6
    if t.get("offpeak") and in_window(at or now(), t["offpeak"]):
        usd *= t["offpeak_factor"] if t.get("offpeak_factor") is not None else 1.0
    return usd


def has_price(con, model: str) -> bool:
    return con.execute("SELECT 1 FROM price WHERE model=? LIMIT 1", (model,)).fetchone() is not None


def unpriced(con, spec: dict, model: str) -> str | None:
    """Why a call to `model` on provider `spec` cannot be priced, or None when it can (a price, or reported costs)."""
    if spec.get("reports_cost") or has_price(con, model):
        return None
    return (f"no price for model {model!r} on {spec['name']}, and {spec['name']} does not report the charged cost: "
            f"reins spend price {model} INPUT_PER_M OUTPUT_PER_M --source '<the provider's published price page>'")


def reprice(con, model: str, why: str, batch: str | None = None) -> dict:
    """Re-price the 'default'-priced rows of `model` (optionally one batch) from their tokens at the table price.
    Needs a price and a reason (the decision); the old and new totals are kept in spend_reprice."""
    from .store import session as _session
    if not why.strip():
        raise ReinsError("re-pricing ledger rows needs --why (the decision, e.g. its reins decide id)")
    row = con.execute("SELECT input_per_m, output_per_m FROM price WHERE model=? ORDER BY since DESC LIMIT 1", (model,)).fetchone()
    if not row:
        raise ReinsError(f"no price for {model}: reins spend price {model} IN OUT first")
    pi, po = row
    q, args = "SELECT id, amount, tokens_in, tokens_out FROM spend WHERE model=? AND priced='default'", [model]
    if batch:
        q += " AND batch_id=?"; args.append(batch)
    with tx(con):
        rows = con.execute(q, args).fetchall()
        if not rows:
            raise ReinsError(f"no 'default'-priced rows for {model}" + (f" in {batch}" if batch else ""))
        if any(r["tokens_in"] is None or r["tokens_out"] is None for r in rows):
            raise ReinsError("some rows have no token counts; they cannot be re-priced")
        old = sum(r["amount"] for r in rows)
        new = 0.0
        for r in rows:
            amt = r["tokens_in"] * pi / 1e6 + r["tokens_out"] * po / 1e6
            new += amt
            con.execute("UPDATE spend SET amount=?, priced='repriced' WHERE id=?", (amt, r["id"]))
        con.execute("INSERT INTO spend_reprice (at, model, batch_id, rows, old_usd, new_usd, input_per_m, output_per_m, why,"
                    " session) VALUES (?,?,?,?,?,?,?,?,?,?)", (now(), model, batch, len(rows), old, new, pi, po, why, _session()))
    return {"model": model, "batch": batch, "rows": len(rows), "old_usd": round(old, 4), "new_usd": round(new, 4)}


def set_price(con, model: str, input_per_m: float, output_per_m: float, source: str = "", *,
              cached_input_per_m: float | None = None, offpeak: str | None = None,
              offpeak_factor: float | None = None) -> None:
    if offpeak is not None:
        if offpeak_factor is None:
            raise ReinsError("--offpeak needs --offpeak-factor (the share of the price charged in that window)")
        in_window(now(), offpeak)                            # refuses a malformed window before it is stored
    with tx(con):
        con.execute("INSERT OR REPLACE INTO price (model, input_per_m, output_per_m, since, source, cached_input_per_m,"
                    " offpeak, offpeak_factor) VALUES (?,?,?,?,?,?,?,?)",
                    (model, input_per_m, output_per_m, now(), source, cached_input_per_m, offpeak, offpeak_factor))


def reconcile(con, provider: str, start: str, end: str, why: str, apply: bool = False) -> dict:
    """Scale `provider`'s priced rows in [start, end) so they add up to what its balance really lost in that window.
    The balance is the truth: consumed = the sum of every fall between consecutive balance samples (a rise is a
    top-up). For rows booked before the gateway priced as billed (cache hits, off-peak). Without `apply` it only
    reports. Rows the provider priced itself, cache rows and $0 rows are left alone; old/new kept in spend_reprice."""
    from .store import session as _session
    if not why.strip():
        raise ReinsError("reconciling ledger rows needs --why (the decision)")
    if end > now()[:len(end)]:
        raise ReinsError(f"the window must have ended: {end} is not past")
    bal = [r[0] for r in con.execute("SELECT balance FROM balance_sample WHERE provider=? AND balance IS NOT NULL AND"
                                     " at>=? AND at<? ORDER BY id", (provider, start, end))]
    if len(bal) < 2:
        raise ReinsError(f"no balance history for {provider} between {start} and {end}")
    consumed = sum(a - b for a, b in zip(bal, bal[1:]) if b < a)
    rows = con.execute("SELECT id, amount FROM spend WHERE provider=? AND at>=? AND at<? AND amount>0"
                       " AND priced IN ('table', 'repriced', 'default')", (provider, start, end)).fetchall()
    old = sum(r["amount"] for r in rows)
    if not rows or old <= 0:
        raise ReinsError(f"no priced {provider} rows between {start} and {end}")
    f = consumed / old
    out = {"provider": provider, "start": start, "end": end, "rows": len(rows), "booked_usd": round(old, 4),
           "balance_drop_usd": round(consumed, 4), "factor": round(f, 4), "applied": apply}
    if apply:
        with tx(con):
            for r in rows:
                con.execute("UPDATE spend SET amount=?, priced='reconciled' WHERE id=?", (r["amount"] * f, r["id"]))
            con.execute("INSERT INTO spend_reprice (at, model, batch_id, rows, old_usd, new_usd, input_per_m, output_per_m,"
                        " why, session) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (now(), f"{provider}:* {start}..{end} (balance)", None, len(rows), old, consumed, 0, 0, why,
                         _session()))
    return out


def estimate(con, batch: str, stage: str, model: str) -> float:
    """Expected cost of one uncached call: this batch+stage's average, else this model's global average, else config."""
    for q, args in (("SELECT AVG(amount) FROM spend WHERE batch_id=? AND stage=? AND model=? AND cache_hit=0 AND amount>0",
                     (batch, stage, model)),
                    ("SELECT AVG(amount) FROM (SELECT amount FROM spend WHERE model=? AND cache_hit=0 AND amount>0"
                     " ORDER BY id DESC LIMIT 200)", (model,))):
        v = con.execute(q, args).fetchone()[0]
        if v:
            return float(v)
    return float(config()["default_call_estimate"])


# ------------------------------------------------------------------ the pool: all sessions together
LIMITS = ("hourly_cap", "daily_cap", "weekly_cap", "max_batch_cap", "per_session_daily_cap")
DEFAULT_POOLS = {"production": ["production", "rework"]}     # every other batch type is development


def pools() -> dict[str, dict]:
    """The budget pools: config.toml [pool.<name>] tables, each with `types` (batch types it pays for) and any of
    LIMITS. One pool without `types` (or the pool named development) takes every type no other pool claims. With no
    [pool.<name>] tables there are still two pools, production and development, limited only by the machine's [pool]."""
    raw = {k: v for k, v in config()["pool"].items() if isinstance(v, dict)}
    out = {}
    for name, types in DEFAULT_POOLS.items():
        out[name] = {"types": types}
    out.setdefault("development", {"types": None})
    for name, t in raw.items():
        out[name] = {**out.get(name, {}), **t}
        if "types" not in t and name not in DEFAULT_POOLS:
            out[name]["types"] = None
    return out


def pool_of(type_: str) -> str:
    ps = pools()
    for name, p in ps.items():
        if p.get("types") and type_ in p["types"]:
            return name
    return next((n for n, p in ps.items() if not p.get("types")), "development")


def _types_of(pool: str | None) -> list[str] | None:
    """The batch types a pool pays for (None: all of them, the machine)."""
    if pool is None:
        return None
    from .names import BATCH_TYPES
    return [t for t in BATCH_TYPES if pool_of(t) == pool]


WINDOWS = ("hour", "today", "week")


def pool_usage(con, pool: str | None = None, open_caps: bool = True, windows=WINDOWS, sessions: bool = True) -> dict:
    """Spent + reserved: last hour, today, this week; today per owning session. For one pool, or the machine (None).
    A cap check runs under the write lock of every paid call, so it asks only for what its caps use: open_caps=False
    leaves out what live batches may still spend (the board shows it), `windows` the time windows it has a cap for (the
    week reads ~100k rows), sessions=False the per-session sums; a window not asked for is None."""
    import datetime as _dt
    now_ = _dt.datetime.now()
    hour = (now_ - _dt.timedelta(hours=1)).isoformat(timespec="seconds")
    today = now_.date().isoformat()
    week = (now_.date() - _dt.timedelta(days=7)).isoformat()
    types = _types_of(pool)
    extra, args = ("", ()) if types is None else (f" AND b.type IN ({','.join('?' * len(types))})", tuple(types))

    def spent_since(ts):
        s = con.execute(f"SELECT COALESCE(SUM(amount),0) FROM spend s JOIN batch b USING (batch_id) WHERE s.at>=?{extra}", (ts, *args)).fetchone()[0]
        r = con.execute(f"SELECT COALESCE(SUM(amount),0) FROM spend_reserve s JOIN batch b USING (batch_id) WHERE state='open' AND s.at>=?{extra}",
                        (ts, *args)).fetchone()[0]
        return s + r

    by_session = {r[0]: r[1] for r in con.execute(
        f"SELECT b.owner_session, COALESCE(SUM(s.amount),0) FROM spend s JOIN batch b USING (batch_id) WHERE s.at>=?{extra}"
        " GROUP BY b.owner_session", (today, *args))} if sessions else {}
    since = {"hour": hour, "today": today, "week": week}
    return {**{w: spent_since(since[w]) if w in windows else None for w in WINDOWS}, "today_by_session": by_session,
            # what live batches may still spend (not their full caps)
            "open_caps": commitment(con, pool=pool)["held_total"] if open_caps else None}


def pools_view(con) -> list[dict]:
    """Each pool and the machine: limits, today, this week, what live batches may still spend (the board's cost page)."""
    out = []
    machine = {k: v for k, v in config()["pool"].items() if k in LIMITS}
    for name, p in [(None, {"types": None, **machine})] + list(pools().items()):
        u = pool_usage(con, name)
        out.append({"pool": name or "machine", "types": _types_of(name) if name else None,
                    "limits": {k: p[k] for k in LIMITS if k in p}, "hour": round(u["hour"], 2), "today": round(u["today"], 2),
                    "week": round(u["week"], 2), "held": round(u["open_caps"], 2)})
    return out


DORMANT_H = 24       # a batch paused this long holds no budget; resuming it is checked again at every paid call


def commitment(con, exclude: str | None = None, pool: str | None = None) -> dict:
    """What a pool (or the machine) is really committed to today: money spent or reserved today, plus what live batches
    may still spend (cap minus everything they already spent, over all days). A batch paused for a day or more holds
    nothing.

    Until 2026-10-21 the approval check added the full caps of every unclosed batch, mostly money spent days before,
    and compared that to the DAILY cap: it refused a $1.50 experiment on a day with $0 spent, and in ten days the
    daily cap was raised 20 -> 40 -> 80 -> 150 -> 200 -> 260 to get past it, while no day ever spent more than $73."""
    from . import batches
    import datetime as _dt
    today = _dt.date.today().isoformat()
    types = _types_of(pool)
    extra, args = ("", ()) if types is None else (f" AND b.type IN ({','.join('?' * len(types))})", tuple(types))
    spent_today = con.execute(f"SELECT COALESCE(SUM(amount),0) FROM spend s JOIN batch b USING (batch_id) WHERE s.at>=?{extra}",
                              (today, *args)).fetchone()[0]
    reserved = con.execute(f"SELECT COALESCE(SUM(amount),0) FROM spend_reserve s JOIN batch b USING (batch_id) WHERE state='open'{extra}",
                           args).fetchone()[0]
    held = []
    for b in con.execute(f"SELECT batch_id, status, spend_cap FROM batch b WHERE status IN ('open','running','paused') AND spend_cap>0{extra}",
                         args):
        if b["batch_id"] == exclude:
            continue
        idle = batches.idle_hours(con, b["batch_id"])
        if b["status"] == "paused" and idle is not None and idle >= DORMANT_H:
            continue
        spent = con.execute("SELECT COALESCE(SUM(amount),0) FROM spend WHERE batch_id=?", (b["batch_id"],)).fetchone()[0]
        left = max(0.0, b["spend_cap"] - spent)
        if left > 0.005:
            held.append({"batch_id": b["batch_id"], "status": b["status"], "cap": b["spend_cap"], "spent": round(spent, 2),
                         "left": round(left, 2)})
    held.sort(key=lambda h: -h["left"])
    return {"today": round(spent_today + reserved, 2), "held": held, "held_total": round(sum(h["left"] for h in held), 2)}


def limits_for(type_: str) -> list[tuple[str, dict]]:
    """[(label, limits)] a batch of this type answers to: the machine's [pool], then its own pool's."""
    machine = {k: v for k, v in config()["pool"].items() if k in LIMITS}
    name = pool_of(type_)
    own = {k: v for k, v in pools().get(name, {}).items() if k in LIMITS}
    return [("machine", machine), (f"{name} pool", own)] if own else [("machine", machine)]


def pool_check(con, batch: str, amount: float) -> None:
    """Would this spend break the machine's pool or the batch's own (production / development)? Raises CapReached."""
    b = batches.get(con, batch)
    for label, lim in limits_for(b["type"]):
        u = pool_usage(con, None if label == "machine" else pool_of(b["type"]), open_caps=False,
                       windows=[w for k, w in (("hourly_cap", "hour"), ("daily_cap", "today"), ("weekly_cap", "week")) if k in lim],
                       sessions="per_session_daily_cap" in lim)
        if "hourly_cap" in lim and u["hour"] + amount > lim["hourly_cap"]:
            raise CapReached(f"{label}: ${u['hour']:.2f} spent in the last hour + ${amount:.3f} > hourly cap ${lim['hourly_cap']:.2f}")
        if "daily_cap" in lim and u["today"] + amount > lim["daily_cap"]:
            raise CapReached(f"{label}: ${u['today']:.2f} spent today + ${amount:.3f} > daily cap ${lim['daily_cap']:.2f}")
        if "weekly_cap" in lim and u["week"] + amount > lim["weekly_cap"]:
            raise CapReached(f"{label}: ${u['week']:.2f} spent this week + ${amount:.3f} > weekly cap ${lim['weekly_cap']:.2f}")
        sess = b["owner_session"]
        if sess and "per_session_daily_cap" in lim and u["today_by_session"].get(sess, 0) + amount > lim["per_session_daily_cap"]:
            raise CapReached(f"{label}: session {sess[:8]} spent ${u['today_by_session'][sess]:.2f} today + ${amount:.3f} > "
                             f"per-session daily cap ${lim['per_session_daily_cap']:.2f}")


PROVIDER_LIMITS = ("hourly_cap", "daily_cap", "weekly_cap")


class ProviderCapReached(CapReached):
    """One provider's own limit (config.toml [providers.<name>] daily_cap ...), not the batch's or a pool's."""


def provider_usage(con, ledger: str) -> dict:
    """Spent + held on one provider (every batch): last hour, today, the same window as the pools' week."""
    import datetime as _dt
    now_ = _dt.datetime.now()
    out = {}
    for k, ts in (("hour", (now_ - _dt.timedelta(hours=1)).isoformat(timespec="seconds")), ("today", now_.date().isoformat()),
                  ("week", (now_.date() - _dt.timedelta(days=7)).isoformat())):
        s = con.execute("SELECT COALESCE(SUM(amount),0) FROM spend WHERE provider=? AND at>=?", (ledger, ts)).fetchone()[0]
        r = con.execute("SELECT COALESCE(SUM(amount),0) FROM spend_reserve WHERE state='open' AND provider=? AND at>=?",
                        (ledger, ts)).fetchone()[0]
        out[k] = s + r
    return out


def provider_limits(ledger: str) -> tuple[str, dict]:
    """(provider name, its limits) for a ledger name; no limits when the provider is unknown or sets none."""
    from . import providers
    spec = providers.by_ledger(ledger) or {}
    return spec.get("name", ledger), {k: float(spec[k]) for k in PROVIDER_LIMITS if spec.get(k) is not None}


def provider_check(con, ledger: str, amount: float) -> None:
    """Would this spend break the provider's own hourly / daily / weekly cap? Raises ProviderCapReached."""
    name, lim = provider_limits(ledger)
    if not lim:
        return
    u = provider_usage(con, ledger)
    for k, window in (("hourly_cap", "hour"), ("daily_cap", "today"), ("weekly_cap", "week")):
        if k in lim and u[window] + amount > lim[k]:
            when = {"hour": "in the last hour", "today": "today", "week": "this week"}[window]
            raise ProviderCapReached(
                f"provider {name}: ${u[window]:.2f} spent {when} + ${amount:.3f} > {k.replace('_', ' ')} ${lim[k]:.2f} "
                f"(raise it: reins config set providers.{name}.{k} USD --why '...')")


def caps(con, batch: str, stage: str) -> tuple[float, float | None]:
    b = batches.get(con, batch)
    st = con.execute("SELECT spend_cap FROM batch_stage WHERE batch_id=? AND stage=?", (batch, stage)).fetchone()
    if not st:
        raise ReinsError(f"stage {stage!r} is not planned in {batch}")
    return b["spend_cap"], st["spend_cap"]


def reserve(con, batch: str, stage: str, amount: float, provider: str | None = None) -> int:
    """Hold `amount` against the caps (and `provider`'s own, a ledger name). Raises CapReached (nothing reserved) when
    it would not fit."""
    with tx(con):
        b = batches.get(con, batch)
        if b["status"] != "running":
            raise ReinsError(f"batch {batch} is {b['status']}; paid calls run only while it is running")
        bcap, scap = caps(con, batch, stage)
        if bcap <= 0:
            raise CapReached(f"{batch}: spend cap is $0 -- paid stages need `reins batch approve {batch} --cap USD`")
        used_b = batches.spent(con, batch)
        if used_b + amount > bcap:
            raise CapReached(f"{batch}: ${used_b:.3f} used/reserved + ${amount:.3f} > batch cap ${bcap:.2f}")
        if scap is not None:
            used_s = batches.spent(con, batch, stage)
            if used_s + amount > scap:
                raise CapReached(f"{batch}/{stage}: ${used_s:.3f} + ${amount:.3f} > stage cap ${scap:.2f}")
        pool_check(con, batch, amount)
        if provider:
            provider_check(con, provider, amount)
        cur = con.execute("INSERT INTO spend_reserve (at, batch_id, stage, amount, state, provider) VALUES (?,?,?,?, 'open', ?)",
                          (now(), batch, stage, amount, provider))
        return cur.lastrowid


REMOTE = "remote:"                 # spend of a remote client: batch_id = remote:<client>:<its batch> (no batch row here)


def remote_id(client: str, batch: str) -> str:
    return f"{REMOTE}{client}:{batch}"


def client_limits(client: str) -> dict:
    """config.toml [remote_clients.<name>] hourly_cap / daily_cap / weekly_cap (USD). A client with no section is
    unknown: the gateway refuses it, so a token file alone never grants spending."""
    sec = (config().get("remote_clients") or {}).get(client)
    if not isinstance(sec, dict):
        raise ReinsError(f"remote client {client!r} is not configured ([remote_clients.{client}] in config.toml)")
    return {k: float(sec[k]) for k in PROVIDER_LIMITS if sec.get(k) is not None}


def client_usage(con, client: str) -> dict:
    """Spent + held by one remote client, every one of its batches: last hour, today, last 7 days."""
    import datetime as _dt
    n = _dt.datetime.now()
    like = remote_id(client, "%")
    out = {}
    for k, ts in (("hour", (n - _dt.timedelta(hours=1)).isoformat(timespec="seconds")), ("today", n.date().isoformat()),
                  ("week", (n.date() - _dt.timedelta(days=7)).isoformat())):
        s = con.execute("SELECT COALESCE(SUM(amount),0) FROM spend WHERE batch_id LIKE ? AND at>=?", (like, ts)).fetchone()[0]
        r = con.execute("SELECT COALESCE(SUM(amount),0) FROM spend_reserve WHERE state='open' AND batch_id LIKE ? AND at>=?",
                        (like, ts)).fetchone()[0]
        out[k] = s + r
    return out


def reserve_remote(con, client: str, batch: str, stage: str, amount: float, provider: str | None = None) -> int:
    """reserve() for a remote client's call: its own caps (it has no batch row on this machine; its batch caps are
    checked by its own reins before the call reaches here) and the provider's, which every machine shares."""
    with tx(con):
        lim = client_limits(client)
        if not lim:
            raise CapReached(f"remote client {client}: no cap set (reins config set remote_clients.{client}.daily_cap USD)")
        u = client_usage(con, client)
        for k, window in (("hourly_cap", "hour"), ("daily_cap", "today"), ("weekly_cap", "week")):
            if k in lim and u[window] + amount > lim[k]:
                when = {"hour": "in the last hour", "today": "today", "week": "this week"}[window]
                raise CapReached(f"remote client {client}: ${u[window]:.2f} spent {when} + ${amount:.3f} > "
                                 f"{k.replace('_', ' ')} ${lim[k]:.2f} (on the shared gateway: reins config set "
                                 f"remote_clients.{client}.{k} USD --why '...')")
        if provider:
            provider_check(con, provider, amount)
        cur = con.execute("INSERT INTO spend_reserve (at, batch_id, stage, amount, state, provider) VALUES (?,?,?,?, 'open', ?)",
                          (now(), remote_id(client, batch), stage, amount, provider))
        return cur.lastrowid


def settle(con, reserve_id: int, *, provider: str, model: str, amount: float, priced: str, tokens_in: int | None,
           tokens_out: int | None, cache_hit: bool, request_sha: str, http_status: int | None,
           module_version: str | None = None, tokens_cached: int | None = None) -> None:
    with tx(con):
        r = con.execute("SELECT * FROM spend_reserve WHERE id=?", (reserve_id,)).fetchone()
        if not r or r["state"] != "open":
            raise ReinsError(f"reserve {reserve_id} is not open")
        con.execute("UPDATE spend_reserve SET state='settled' WHERE id=?", (reserve_id,))
        con.execute("INSERT INTO spend (at, batch_id, stage, module_version, provider, model, amount, priced, tokens_in,"
                    " tokens_out, cache_hit, request_sha, reserve_id, http_status, tokens_cached)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (now(), r["batch_id"], r["stage"], module_version, provider, model, amount, priced, tokens_in,
                     tokens_out, int(cache_hit), request_sha, reserve_id, http_status, tokens_cached))


def release(con, reserve_id: int) -> None:
    """The call never happened (network error, refused): give the hold back."""
    with tx(con):
        con.execute("UPDATE spend_reserve SET state='released' WHERE id=? AND state='open'", (reserve_id,))


def record_free(con, batch: str, stage: str, *, provider: str, model: str, request_sha: str,
                module_version: str | None = None) -> None:
    """A cache hit: nothing charged, still a row (hit rate feeds the estimate)."""
    with tx(con):
        con.execute("INSERT INTO spend (at, batch_id, stage, module_version, provider, model, amount, priced, cache_hit,"
                    " request_sha) VALUES (?,?,?,?,?,?,0,'cache',1,?)",
                    (now(), batch, stage, module_version, provider, model, request_sha))


def summary(con, batch: str) -> dict:
    rows = con.execute("SELECT stage, model, COUNT(*) n, SUM(cache_hit) hits, SUM(amount) usd,"
                       " SUM(priced='default') default_priced FROM spend WHERE batch_id=?"
                       " GROUP BY stage, model ORDER BY stage, model", (batch,)).fetchall()
    bcap = batches.get(con, batch)["spend_cap"]
    out = {"batch": batch, "cap": bcap, "spent": round(batches.spent(con, batch), 4),
           "by_stage_model": [dict(r) for r in rows]}
    guessed = [r["model"] for r in rows if r["default_priced"]]
    if guessed:
        out["warning"] = (f"amounts of {', '.join(guessed)} are guessed (no price, provider reported no cost): "
                          "reins spend price MODEL IN OUT, then decide on reins spend reprice")
    return out


def weekly(con, weeks: int = 8) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT strftime('%Y-W%W', at) week, b.project, SUM(amount) usd, COUNT(*) calls, SUM(cache_hit) hits"
        " FROM spend s JOIN batch b USING (batch_id) GROUP BY week, b.project ORDER BY week DESC LIMIT ?", (weeks * 5,))]


# ------------------------------------------------------------------ provider balances (free endpoints)
def _key(ledger: str) -> str | None:
    from . import providers
    spec = providers.by_ledger(ledger)
    k = providers.key(spec) if spec else None
    return k or None


def poll_balance(con, ledger: str) -> dict | None:
    """One sample of a provider's balance from the free account endpoint it declares. None when it has none or no key."""
    import json as _json
    import urllib.request
    from . import providers
    spec = providers.by_ledger(ledger)
    k = _key(ledger)
    if not spec or not spec.get("balance") or not k:
        return None
    try:
        req = urllib.request.Request(spec["balance"]["url"], headers={"Authorization": "Bearer " + k})
        bal, used, detail = providers.parse_balance(spec["balance"]["parse"], _json.load(urllib.request.urlopen(req, timeout=20)))
    except Exception as e:                                                      # noqa: BLE001
        with tx(con):
            con.execute("INSERT INTO balance_sample (at, provider, detail) VALUES (?,?,?)", (now(), ledger, f"error: {e!s}"[:200]))
        return None
    with tx(con):
        con.execute("INSERT INTO balance_sample (at, provider, balance, usage_total, detail) VALUES (?,?,?,?,?)",
                    (now(), ledger, bal, used, detail))
    return {"provider": ledger, "balance": bal, "usage_total": used, "detail": detail}


def ledgers(con) -> list[str]:
    """Providers worth a card: in use by this installation, or present in the spend ledger."""
    from . import providers
    names = [p["ledger"] for p in providers.in_use()]
    names += [r[0] for r in con.execute("SELECT DISTINCT provider FROM spend") if r[0] and r[0] not in names]
    return names


def poll_balances(con) -> list[dict]:
    return [r for p in ledgers(con) if (r := poll_balance(con, p))]


def cost_view(con) -> list[dict]:
    """One card per provider: balance, spend today / this week (from balance samples where the provider reports usage,
    else from the gateway ledger), last call, calls today."""
    import datetime as _dt
    today = _dt.date.today().isoformat()
    week = (_dt.date.today() - _dt.timedelta(days=7)).isoformat()
    out = []
    from . import providers
    for p in ledgers(con):
        spec = providers.by_ledger(p) or {}
        latest = con.execute("SELECT * FROM balance_sample WHERE provider=? AND balance IS NOT NULL ORDER BY id DESC LIMIT 1", (p,)).fetchone()
        first_today = con.execute("SELECT * FROM balance_sample WHERE provider=? AND balance IS NOT NULL AND at>=? ORDER BY id LIMIT 1",
                                  (p, today)).fetchone()
        first_week = con.execute("SELECT * FROM balance_sample WHERE provider=? AND balance IS NOT NULL AND at>=? ORDER BY id LIMIT 1",
                                 (p, week)).fetchone()
        led_today = con.execute("SELECT COALESCE(SUM(amount),0), COUNT(*), MAX(at) FROM spend WHERE provider=? AND at>=?", (p, today)).fetchone()
        led_week = con.execute("SELECT COALESCE(SUM(amount),0) FROM spend WHERE provider=? AND at>=?", (p, week)).fetchone()[0]
        by_batch = [dict(r) for r in con.execute(
            "SELECT batch_id, ROUND(SUM(amount),2) usd FROM spend WHERE provider=? AND at>=? GROUP BY batch_id ORDER BY 2 DESC LIMIT 4", (p, week))]
        spent_today = spent_week = None
        src = "ledger"
        if latest and first_today:
            spent_today = round(first_today["balance"] - latest["balance"], 2); src = "balance"
        if latest and first_week:
            spent_week = round(first_week["balance"] - latest["balance"], 2)
        est = con.execute("SELECT COUNT(*) FROM spend WHERE provider=? AND priced='table' AND at>=?", (p, today)).fetchone()[0]
        out.append({"provider": p, "estimated_calls_today": est, "balance": latest["balance"] if latest else None,
                    "balance_at": latest["at"] if latest else None, "has_endpoint": bool(spec.get("balance")), "per_call": spec.get("kind") == "get",
                    "key_present": _key(p) is not None,
                    "spent_today": spent_today if spent_today is not None else round(led_today[0], 2),
                    "spent_week": spent_week if spent_week is not None else round(led_week, 2),
                    "spend_source": src, "calls_today": led_today[1], "last_call": led_today[2],
                    "by_batch": by_batch, "error": (latest is None and _key(p) is not None and bool(spec.get("balance"))),
                    "limits": provider_limits(p)[1]})
    return out


# ------------------------------------------------------------------ all-time spend: ledger + imported history, reconciled
IMPORT_COLUMNS = ("day", "provider", "model", "purpose", "batch", "calls", "tokens_in", "tokens_out", "amount", "priced", "note")


def import_history(con, path, project: str, source: str) -> dict:
    """Spend that happened before (or outside) the gateway, from a CSV with IMPORT_COLUMNS (day, batch, calls,
    tokens and note may be empty). Append-only; the same file (by content) is refused the second time."""
    import csv as _csv
    from pathlib import Path as _P
    from . import names
    p = _P(path)
    sha = names.sha256_file(p)
    rows = list(_csv.DictReader(p.open(encoding="utf-8-sig")))
    missing = [c for c in ("provider", "model", "purpose", "amount", "priced") if c not in (rows[0].keys() if rows else [])]
    if not rows or missing:
        raise ReinsError(f"{p}: needs columns {', '.join(IMPORT_COLUMNS)} (missing {missing or 'rows'})")
    def num(v, f=float):
        return f(v) if v not in (None, "") else None
    with tx(con):
        if con.execute("SELECT 1 FROM spend_import_file WHERE import_id=?", (sha,)).fetchone():
            raise ReinsError(f"{p} was already imported (same content)")
        con.execute("INSERT INTO spend_import_file VALUES (?,?,?,?,?,?,?,?)",
                    (sha, now(), project, str(p.resolve()), source, len(rows), 0.0, None))
        total = 0.0
        for i, r in enumerate(rows, 1):
            if r["priced"] not in ("provider", "table", "estimate"):
                raise ReinsError(f"row {i}: priced must be provider | table | estimate")
            amt = float(r["amount"]); total += amt
            con.execute("INSERT INTO spend_import (import_id, project, day, provider, model, purpose, batch_label, calls,"
                        " tokens_in, tokens_out, amount, priced, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (sha, project, r.get("day") or None, r["provider"], r["model"], r["purpose"], r.get("batch") or None,
                         num(r.get("calls"), int), num(r.get("tokens_in"), int), num(r.get("tokens_out"), int), amt,
                         r["priced"], r.get("note") or None))
        from .store import session as _session
        con.execute("UPDATE spend_import_file SET usd=?, session=? WHERE import_id=?", (round(total, 4), _session(), sha))
    return {"import_id": sha[:12], "rows": len(rows), "usd": round(total, 2)}


def all_time(con) -> dict:
    """Everything known to have been spent: the gateway ledger (by batch -> project) plus imported history, per
    provider reconciled with the provider's own cumulative usage where it reports one."""
    led = [dict(r) for r in con.execute(
        "SELECT b.project, substr(s.at,1,10) day, s.provider, s.model, s.stage purpose, s.batch_id batch,"
        " COUNT(*) calls, SUM(s.amount) usd, MIN(s.priced) priced"
        " FROM spend s LEFT JOIN batch b USING (batch_id) WHERE s.cache_hit=0"
        " GROUP BY 1,2,3,4,5,6")]
    imp = [dict(r) for r in con.execute(
        "SELECT project, day, provider, model, purpose, batch_label batch, SUM(COALESCE(calls,0)) calls, SUM(amount) usd,"
        " MIN(priced) priced FROM spend_import GROUP BY 1,2,3,4,5,6")]
    for r in led: r["source"] = "ledger"
    for r in imp: r["source"] = "import"
    rows = led + imp

    def group(keys):
        out = {}
        for r in rows:
            k = tuple(r[x] or "" for x in keys)
            g = out.setdefault(k, {**{x: r[x] for x in keys}, "usd": 0.0, "calls": 0, "ledger": 0.0, "import": 0.0})
            g["usd"] += r["usd"] or 0; g["calls"] += r["calls"] or 0; g[r["source"]] += r["usd"] or 0
        return sorted(out.values(), key=lambda g: -g["usd"])
    account = {}
    for r in con.execute("SELECT provider, usage_total, at FROM balance_sample WHERE usage_total IS NOT NULL"
                         " AND id IN (SELECT MAX(id) FROM balance_sample WHERE usage_total IS NOT NULL GROUP BY provider)"):
        account[r["provider"]] = {"usage_total": r["usage_total"], "at": r["at"]}
    by_provider = group(["provider"])
    for g in by_provider:
        a = account.get(g["provider"])
        g["account_usage"] = a["usage_total"] if a else None
        g["account_at"] = a["at"] if a else None
        g["unattributed"] = round(a["usage_total"] - g["usd"], 2) if a else None
    files = [dict(r) for r in con.execute("SELECT import_id, at, project, source, rows, usd FROM spend_import_file ORDER BY at")]
    total = sum(r["usd"] or 0 for r in rows)
    return {"total": round(total, 2), "ledger": round(sum(r["usd"] or 0 for r in led), 2),
            "imported": round(sum(r["usd"] or 0 for r in imp), 2),
            "unattributed": round(sum(g["unattributed"] for g in by_provider if g["unattributed"] and g["unattributed"] > 0), 2),
            "by_provider": by_provider, "by_project": group(["project"]),
            "by_purpose": group(["project", "purpose", "provider", "model"]), "by_batch": group(["project", "batch"]),
            "by_day": group(["day", "provider"]), "undated": round(sum(r["usd"] or 0 for r in rows if not r["day"]), 2),
            "imports": files}
