"""Provider batch mode sends its jobs in parallel (2026-12-17): the POST is answered once the holds are made and the
cache is checked, the jobs go to the provider SEND_WORKERS at a time in the background. 62 jobs sent one after another
took 9.5 minutes (monmouthshire WP2). The caps, the holds and the cache must stay exact."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from reins import batches, gateway, provider_batch, spend
from reins.store import connect


class Slow(BaseHTTPRequestHandler):
    """A provider that takes DELAY s to accept a job; answers 429 to the first `refuse` POSTs; counts concurrency."""
    DELAY = 0.4
    refuse = 0
    fail_all = False
    lock = threading.Lock()
    jobs: dict = {}
    posts = 0
    active = 0
    peak = 0

    def log_message(self, *a):
        pass

    def _out(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        cls = Slow
        with cls.lock:
            cls.posts += 1
            if cls.refuse > 0:
                cls.refuse -= 1
                self._out(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}); return
            cls.active += 1; cls.peak = max(cls.peak, cls.active)
        time.sleep(cls.DELAY)
        with cls.lock:
            cls.active -= 1
            if cls.fail_all:
                self._out(400, {"error": {"code": 400, "message": "bad"}}); return
            name = f"batches/j{len(cls.jobs)}"
            cls.jobs[name] = body["batch"]["input_config"]["requests"]["requests"]
        self._out(200, {"name": name, "metadata": {"state": "BATCH_STATE_PENDING"}})

    def do_GET(self):
        reqs = Slow.jobs.get(self.path.lstrip("/"))
        if reqs is None:
            self._out(404, {"error": "no"}); return
        rows = [{"metadata": r["metadata"],
                 "response": {"candidates": [{"content": {"parts": [{"text": json.dumps({"n": i})}]}, "finishReason": "STOP"}],
                              "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 10}}}
                for i, r in enumerate(reqs)]
        self._out(200, {"name": self.path.lstrip("/"), "done": True, "metadata": {"state": "BATCH_STATE_SUCCEEDED"},
                        "response": {"inlinedResponses": {"inlinedResponses": rows}}})


class ParallelSend(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ("REINS_HOME", "REINS_SESSION")}
        self.tmp = Path(tempfile.mkdtemp(prefix="reins-pbatch-par-"))
        os.environ["REINS_HOME"] = str(self.tmp)
        os.environ["REINS_SESSION"] = "owner"
        Slow.DELAY, Slow.refuse, Slow.fail_all, Slow.jobs, Slow.posts, Slow.active, Slow.peak = 0.4, 0, False, {}, 0, 0, 0
        self._waits = provider_batch.RETRY_WAITS
        provider_batch.RETRY_WAITS = (0.01, 0.01, 0.01)
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        (self.tmp / "config.toml").write_text(f'[providers.gemini]\nbase = "http://127.0.0.1:{self.up.server_port}/openai"\n')
        self.con = connect(self.tmp)
        spend.set_price(self.con, "gemini-3.8-flash", 0.75, 3.75, "test")
        gateway.KEYS.clear(); gateway.KEYS.update(gemini="GEKEY")
        self.srv = gateway.Server(("127.0.0.1", 0), gateway.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        (self.tmp / "cases.txt").write_text("101\n")
        self.b = self.open_batch(5.0)

    def open_batch(self, cap):
        b = batches.open_(self.con, project="p", scope="x-wp1", type_="experiment", purpose="batch mode",
                          case_file=self.tmp / "cases.txt", stages=[batches.parse_stage_spec("judge:paid")], spend_cap=cap)
        batches.stage_start(self.con, b, "judge")
        return b

    def tearDown(self):
        provider_batch.drain(30)
        provider_batch.RETRY_WAITS = self._waits
        self.srv.shutdown(); self.up.shutdown()
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def call(self, method, path, body=None, batch=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {batch or self.b}:judge", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    @staticmethod
    def chat(text):
        return {"messages": [{"role": "user", "content": [{"type": "text", "text": text},
                                                          {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}]}],
                "temperature": 0, "response_format": {"type": "json_object"}, "max_tokens": 4000}

    def post(self, texts, batch=None):
        return self.call("POST", "/p/gemini/v1/batch", {"model": "gemini-3.8-flash", "requests": [self.chat(t) for t in texts]},
                         batch=batch)

    def open_holds(self):
        return self.con.execute("SELECT COUNT(*) FROM spend_reserve WHERE state='open'").fetchone()[0]

    def test_jobs_go_out_in_parallel_and_the_post_does_not_wait(self):
        n = 24
        t0 = time.time()
        jobs = []
        for k in range(n):                                  # the client's loop, one POST after another
            code, d = self.post([f"r{k}a", f"r{k}b"])
            self.assertEqual((code, d["submitted"]), (200, 2))
            jobs.append(d["job"])
        posted = time.time() - t0
        self.assertLess(posted, n * Slow.DELAY / 4)         # no POST waited for the provider
        code, p = self.call("GET", f"/p/gemini/v1/batch/{jobs[-1]}")
        self.assertEqual(p["state"], "pending")             # not sent yet: pending, never an error
        self.assertIn(p["provider_state"], ("queued", "sending"))
        self.assertTrue(provider_batch.drain(30))
        sent = time.time() - t0
        self.assertEqual(Slow.posts, n)                     # each job sent exactly once
        self.assertEqual(Slow.peak, provider_batch.SEND_WORKERS)
        self.assertLess(sent, n * Slow.DELAY / 2)           # serial would be 9.6 s; 8 at a time ~1.2 s
        self.assertEqual(self.open_holds(), 2 * n)          # every request still held until collected
        self.assertEqual(provider_batch.unsent(), [])       # spools gone once sent
        for j in jobs:
            code, p = self.call("GET", f"/p/gemini/v1/batch/{j}")
            self.assertEqual((p["state"], sorted(p["answers"])), ("done", ["0", "1"]))
        self.assertEqual(self.open_holds(), 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM spend WHERE cache_hit=0 AND amount>0").fetchone()[0], 2 * n)
        code, d = self.post(["r0a", "r5b", "new"])          # answered ones come back from the cache, free
        self.assertEqual((d["submitted"], sorted(d["cached"])), (1, ["0", "1"]))

    def test_the_cap_refuses_before_it_is_passed_while_jobs_are_still_queued(self):
        Slow.DELAY = 1.0
        est = spend.estimate(self.con, self.b, "judge", "gemini-3.8-flash") * 0.5
        b = self.open_batch(round(est * 5.5, 6))            # room for 5 requests, not 6
        self.assertEqual(self.post(["a", "b"], batch=b)[0], 200)
        self.assertEqual(self.post(["c", "d"], batch=b)[0], 200)
        code, e = self.post(["e", "f"], batch=b)             # 4 held + 2 > 5.5: refused, nothing more held or sent
        self.assertEqual(code, 402)
        self.assertEqual(batches.get(self.con, b)["status"], "paused")
        self.assertTrue(provider_batch.drain(30))
        self.assertEqual(Slow.posts, 2)                     # the two taken before the cap still went out
        held = self.con.execute("SELECT COALESCE(SUM(amount),0) FROM spend_reserve WHERE state='open' AND batch_id=?",
                                (b,)).fetchone()[0]
        self.assertLessEqual(held, est * 5.5)

    def test_concurrent_posts_never_hold_past_the_cap(self):
        est = spend.estimate(self.con, self.b, "judge", "gemini-3.8-flash") * 0.5
        b = self.open_batch(round(est * 10.5, 6))           # room for 10 requests
        out = []
        ts = [threading.Thread(target=lambda k=k: out.append(self.post([f"p{k}a", f"p{k}b"], batch=b)[0])) for k in range(12)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(out.count(200), 5)
        self.assertTrue(provider_batch.drain(30))
        self.assertEqual(Slow.posts, 5)
        held = self.con.execute("SELECT COUNT(*) FROM spend_reserve WHERE state='open' AND batch_id=?", (b,)).fetchone()[0]
        self.assertEqual(held, 10)

    def test_429_is_retried_and_a_refusal_releases_the_holds(self):
        Slow.refuse = 2
        code, d = self.post(["x"])
        self.assertTrue(provider_batch.drain(30))
        self.assertEqual(Slow.posts, 3)                     # 429, 429, taken
        self.assertEqual(self.call("GET", f"/p/gemini/v1/batch/{d['job']}")[1]["state"], "done")
        Slow.fail_all = True
        code, d = self.post(["y", "z"])
        self.assertEqual(code, 200)
        self.assertTrue(provider_batch.drain(30))
        self.assertEqual(self.open_holds(), 0)              # never taken: no money held
        code, p = self.call("GET", f"/p/gemini/v1/batch/{d['job']}")
        self.assertEqual((p["state"], p["answers"]), ("failed", {}))
        self.assertIn("HTTP 400", p["error"])
        self.assertEqual(provider_batch.unsent(), [])

    def test_a_restart_sends_the_queued_and_fails_the_half_sent(self):
        jq = provider_batch.new_job({"provider": "gemini", "name": None, "send": "queued", "batch": self.b, "stage": "judge",
                                     "model": "gemini-3.8-flash", "mv": None, "drift": False, "discount": 0.5, "via": None,
                                     "rc": None, "items": [[0, "sha-q", spend.reserve(self.con, self.b, "judge", 0.001, "gemini"), 0]]})
        provider_batch.write_spool(jq, [("sha-q", {**self.chat("q"), "model": "gemini-3.8-flash"})])
        js = provider_batch.new_job({"provider": "gemini", "name": None, "send": "sending", "batch": self.b, "stage": "judge",
                                     "model": "gemini-3.8-flash", "mv": None, "drift": False, "discount": 0.5, "via": None,
                                     "rc": None, "items": [[0, "sha-s", spend.reserve(self.con, self.b, "judge", 0.001, "gemini"), 0]]})
        provider_batch.write_spool(js, [("sha-s", {**self.chat("s"), "model": "gemini-3.8-flash"})])
        gateway.resume_sending()
        self.assertTrue(provider_batch.drain(30))
        self.assertEqual(Slow.posts, 1)                     # only the queued one
        self.assertEqual(provider_batch.load_job(jq)["send"], "sent")
        self.assertEqual(provider_batch.load_job(js)["state"], "failed")
        self.assertEqual(self.open_holds(), 1)              # the sent one keeps its hold until collected
        self.assertEqual(provider_batch.unsent(), [])


if __name__ == "__main__":
    unittest.main()
