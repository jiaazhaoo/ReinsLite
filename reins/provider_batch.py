"""Provider batch mode (C9): many chat requests sent as ONE provider batch job, at the provider's batch price.

    POST /p/<provider>/v1/batch          {"model": M, "requests": [<chat body>, ...]}
         -> {"job": ID, "cached": {"<index>": <chat answer>}, "submitted": N}
    GET  /p/<provider>/v1/batch/<ID>     -> {"state": "pending" | "done" | "failed", "answers": {"<index>": <chat answer>}}

Both carry the usual `Authorization: Bearer <batch_id>[:<stage>]`. A request already in the gateway cache comes back at
once (free) and is not submitted; the rest is reserved at the estimate x the provider's `batch_discount`, settled when
the job is collected, and every answer is cached under its own request (so a later run, batch or not, gets it free).
Answers come back in the chat-completions shape the client already parses.

A provider supports this when its spec names a `batch` adapter (reins/providers.py); today one: "gemini_native" --
Google's generativelanguage batchGenerateContent with inline requests (the job's whole body must stay under ~20 MB;
the client splits). Jobs live in $REINS_HOME/batch_jobs/<ID>.json until collected.

Sending (2026-12-17): the POST is answered as soon as the holds are made and the cache is checked; the job then goes to
the provider in the background, SEND_WORKERS at a time (429 / 503 retried after RETRY_WAITS). Sending one ~15 MB job
takes ~8 s, of which ~2 s is the upload: one after another, 62 jobs took 9.5 minutes (monmouthshire WP2, 1,974
requests), in parallel they are bound by the upload alone. Until it is sent a job polls as "pending" (provider_state
queued | sending); a job the provider refused polls as "failed" with its holds released. The requests wait in
<ID>.body.json until sent; a gateway restart sends the queued ones again, and fails (holds released) one that was
being sent, since nobody knows whether the provider took it.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

from .store import home

DONE = ("JOB_STATE_SUCCEEDED", "BATCH_STATE_SUCCEEDED")
FAILED = ("JOB_STATE_FAILED", "BATCH_STATE_FAILED", "JOB_STATE_CANCELLED", "BATCH_STATE_CANCELLED",
          "JOB_STATE_EXPIRED", "BATCH_STATE_EXPIRED")


def jobs_dir():
    d = home() / "batch_jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ gemini_native: chat body <-> Gemini native
def native_base(spec: dict) -> str:
    return spec.get("batch_base") or spec["base"].rstrip("/").removesuffix("/openai")


def to_native(body: dict) -> dict:
    """One OpenAI-style chat body -> a GenerateContentRequest (text + inline base64 images, JSON output, temperature)."""
    contents = []
    for m in body.get("messages", []):
        parts = []
        c = m.get("content")
        for p in ([{"type": "text", "text": c}] if isinstance(c, str) else c or []):
            if p.get("type") == "text":
                parts.append({"text": p["text"]})
            elif p.get("type") == "image_url":
                url = p["image_url"]["url"]
                head, _, data = url.partition(",")
                mime = head.removeprefix("data:").split(";")[0] or "image/jpeg"
                parts.append({"inline_data": {"mime_type": mime, "data": data}})
        contents.append({"role": "model" if m.get("role") == "assistant" else "user", "parts": parts})
    gen = {}
    if "temperature" in body:
        gen["temperature"] = body["temperature"]
    if body.get("max_tokens"):
        gen["maxOutputTokens"] = body["max_tokens"]
    if (body.get("response_format") or {}).get("type") == "json_object":
        gen["responseMimeType"] = "application/json"
    if body.get("media_resolution"):                  # e.g. MEDIA_RESOLUTION_HIGH: image detail (native default may be lower)
        gen["mediaResolution"] = body["media_resolution"]
    if body.get("reasoning_effort"):                  # OpenAI-style effort -> Gemini thinking level (low | high)
        gen["thinkingConfig"] = {"thinkingLevel": body["reasoning_effort"]}
    return {"contents": contents, "generationConfig": gen}


def from_native(resp: dict, model: str) -> dict:
    """A GenerateContentResponse -> a chat-completions answer; thinking tokens are counted as output (they are billed)."""
    cand = (resp.get("candidates") or [{}])[0]
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
    u = resp.get("usageMetadata") or {}
    pin = u.get("promptTokenCount", 0)
    out = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
    return {"object": "chat.completion", "model": model, "batch": True,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": (cand.get("finishReason") or "").lower()}],
            "usage": {"prompt_tokens": pin, "completion_tokens": out, "total_tokens": pin + out}}


def _call(method: str, url: str, key: str, payload: dict | None = None, timeout: float = 300) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, data=json.dumps(payload).encode() if payload is not None else None,
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:   # 0: unreachable / cut off (maybe received)
        return 0, json.dumps({"error": f"provider unreachable: {e}"}).encode()


def submit(spec: dict, key: str, model: str, items: list[tuple[str, dict]]) -> tuple[int, dict]:
    """items = [(request sha, chat body)] -> (HTTP status, provider answer: the batch operation)."""
    reqs = [{"request": to_native(b), "metadata": {"key": sha}} for sha, b in items]
    payload = {"batch": {"display_name": f"reins-{uuid.uuid4().hex[:8]}",
                         "input_config": {"requests": {"requests": reqs}}}}
    code, raw = _call("POST", f"{native_base(spec)}/models/{model}:batchGenerateContent", key, payload)
    try:
        return code, json.loads(raw)
    except json.JSONDecodeError:
        return code, {"error": raw[:500].decode("utf-8", "replace")}


def poll(spec: dict, key: str, name: str) -> tuple[str, dict[str, dict] | None, str]:
    """-> (pending | done | failed, {request sha: native response or {"error": ...}} when done, provider state)."""
    code, raw = _call("GET", f"{native_base(spec)}/{name}", key, timeout=120)
    if code != 200:
        return "pending", None, f"HTTP {code}"
    op = json.loads(raw)
    meta = op.get("metadata") or {}
    state = meta.get("state") or (op.get("response") or {}).get("state") or ""
    if op.get("error") or state in FAILED:
        return "failed", None, state or json.dumps(op.get("error"))[:200]
    if not op.get("done") and state not in DONE:
        return "pending", None, state
    out = (op.get("response") or {}).get("inlinedResponses") or (meta.get("output") or {}).get("inlinedResponses") or {}
    rows = out.get("inlinedResponses", out) if isinstance(out, dict) else out
    answers = {}
    for r in rows or []:
        sha = (r.get("metadata") or {}).get("key")
        if sha:
            answers[sha] = r.get("response") or {"error": r.get("error") or "no response"}
    return "done", answers, state


ADAPTERS = {"gemini_native": (submit, poll)}


def write_atomic(p, data: bytes) -> None:
    """Whole file or nothing: a poll reading a job while the sender saves it never sees half a file."""
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex[:6]}")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def new_job(record: dict) -> str:
    jid = time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
    write_atomic(jobs_dir() / f"{jid}.json", json.dumps(record).encode())
    return jid


def load_job(jid: str) -> dict | None:
    p = jobs_dir() / f"{jid}.json"
    return json.loads(p.read_text()) if p.is_file() and "/" not in jid else None


def save_job(jid: str, record: dict) -> None:
    write_atomic(jobs_dir() / f"{jid}.json", json.dumps(record).encode())


# ------------------------------------------------------------------ sending in the background
SEND_WORKERS = 8                       # jobs on their way to the provider at once
RETRY_CODES = (429, 503)               # the provider took nothing: send again after a wait
RETRY_WAITS = (2, 4, 8, 16, 32, 60)    # seconds (+ up to 25% jitter); then the job fails
_pool: ThreadPoolExecutor | None = None
_queued: set[str] = set()
_lock = threading.Condition()


def spool_path(jid: str):
    return jobs_dir() / f"{jid}.body.json"


def write_spool(jid: str, items: list[tuple[str, dict]]) -> None:
    write_atomic(spool_path(jid), json.dumps(items).encode())


def read_spool(jid: str) -> list[tuple[str, dict]] | None:
    p = spool_path(jid)
    return [tuple(x) for x in json.loads(p.read_bytes())] if p.is_file() else None


def drop_spool(jid: str) -> None:
    spool_path(jid).unlink(missing_ok=True)


def submit_retrying(sub, spec: dict, key: str, model: str, items: list, sleep=time.sleep) -> tuple[int, dict]:
    """sub(...) until it is taken, or refused for good, or RETRY_WAITS are used up."""
    for wait in (*RETRY_WAITS, None):
        code, op = sub(spec, key, model, items)
        if (code == 200 and op.get("name")) or code not in RETRY_CODES or wait is None:
            return code, op
        sleep(wait * (1 + random.random() / 4))
    return code, op


def enqueue(jid: str, send) -> None:
    """send(jid) on one of SEND_WORKERS threads."""
    global _pool
    with _lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=SEND_WORKERS, thread_name_prefix="batch-send")
        _queued.add(jid)
    def run():
        try:
            send(jid)
        finally:
            with _lock:
                _queued.discard(jid)
                _lock.notify_all()
    _pool.submit(run)


def drain(timeout: float = 60) -> bool:
    """Wait until every queued job has been sent or failed (tests, shutdown). False on timeout."""
    end = time.time() + timeout
    with _lock:
        while _queued:
            left = end - time.time()
            if left <= 0:
                return False
            _lock.wait(left)
    return True


def unsent() -> list[str]:
    """Jobs whose requests still wait in a spool file (queued, or cut off while being sent)."""
    return sorted(p.name[:-len(".body.json")] for p in jobs_dir().glob("*.body.json"))
