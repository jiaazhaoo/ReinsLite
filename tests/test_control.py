"""C5, C7, C8, C9, C13: spend ledger and gateway, runner, watchdog, dev lifecycle, gate, decisions, rules."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from reins import batches, decisions, dev, gate, modules, rules, runner, spend, watchdog
from reins.store import ReinsError, connect

REPO_ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reins-ctl-"))
        os.environ["REINS_HOME"] = str(self.tmp)
        os.environ["REINS_SESSION"] = "sess-A"
        os.environ["PYTHONPATH"] = str(REPO_ROOT)
        self.con = connect(self.tmp)
        modules.add(self.con, "judge", "e2e-plan-extract", "model judges of a polygon")
        self.cases = self.tmp / "cases.txt"
        self.cases.write_text("101\n102\n103\n")

    def open(self, specs, type_="experiment", cap=0.0):
        return batches.open_(self.con, project="e2e-plan-extract", scope="sheffield-wp3", type_=type_,
                             purpose="test", case_file=self.cases, stages=[batches.parse_stage_spec(s) for s in specs],
                             spend_cap=cap)


class Spend(Base):
    def test_reserve_settle_caps(self):
        # incident: $0.5 cap overshot to $0.559 by 6 threads counting after the fact
        b = self.open(["judge:paid:cap=1.0"], cap=1.0)
        batches.stage_start(self.con, b, "judge")
        r1 = spend.reserve(self.con, b, "judge", 0.6)
        with self.assertRaises(spend.CapReached):                  # 0.6 held + 0.6 > 1.0 even though nothing settled
            spend.reserve(self.con, b, "judge", 0.6)
        spend.settle(self.con, r1, provider="openrouter", model="m", amount=0.3, priced="provider", tokens_in=10,
                     tokens_out=5, cache_hit=False, request_sha="x", http_status=200)
        r2 = spend.reserve(self.con, b, "judge", 0.6)             # 0.3 settled + 0.6 fits
        spend.release(self.con, r2)
        self.assertAlmostEqual(batches.spent(self.con, b), 0.3)
        self.assertEqual(spend.estimate(self.con, b, "judge", "m"), 0.3)

    def test_zero_cap_refused(self):
        b = self.open(["judge:paid"])
        batches.approve_spend(self.con, b, 1.0)
        batches.stage_start(self.con, b, "judge")
        batches.approve_spend(self.con, b, 0.0)
        with self.assertRaises(spend.CapReached):
            spend.reserve(self.con, b, "judge", 0.01)


class FakeUpstream(BaseHTTPRequestHandler):
    calls = 0
    delay = 0.0

    def log_message(self, *a):
        pass

    def do_POST(self):
        FakeUpstream.calls += 1
        time.sleep(FakeUpstream.delay)
        n = int(self.headers["Content-Length"]); body = json.loads(self.rfile.read(n))
        assert self.headers["Authorization"] == "Bearer REALKEY", self.headers["Authorization"]
        assert body.get("usage") in ({"include": True}, None)
        out = json.dumps({"choices": [{"message": {"content": "{\"verdict\": \"correct\"}"}}],
                          "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.02}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)


class Gateway(Base):
    def setUp(self):
        super().setUp()
        from reins import gateway
        self.gw = gateway
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.upstream = f"http://127.0.0.1:{self.up.server_port}"
        self.bases = {"openrouter": self.upstream}
        self.write_providers()
        gateway.KEYS.clear(); gateway.KEYS["openrouter"] = "REALKEY"
        self.srv = gateway.Server(("127.0.0.1", 0), gateway.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/api/v1/chat/completions"
        FakeUpstream.calls = 0; FakeUpstream.delay = 0.0

    def write_providers(self, **bases):
        """Providers come from the installation's config.toml, as in production (presets + overrides)."""
        self.bases.update(bases)
        (self.tmp / "config.toml").write_text("".join(f'[providers.{n}]\nbase = "{b}"\n' for n, b in self.bases.items()))

    def tearDown(self):
        self.srv.shutdown(); self.up.shutdown()

    def post(self, token, body):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_auth_cache_cap_pause(self):
        b = self.open(["judge:paid"], cap=0.05)
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        code, d = self.post("nope", body)
        self.assertEqual(code, 401)
        code, d = self.post(f"{b}:judge", body)
        self.assertEqual(code, 409)                                 # batch not running yet
        batches.stage_start(self.con, b, "judge")
        code, d = self.post(f"{b}:judge", body)
        self.assertEqual((code, d["choices"][0]["message"]["content"]), (200, '{"verdict": "correct"}'))
        code, d = self.post(f"{b}:judge", body)                     # identical request: cache, no upstream call
        self.assertEqual((code, FakeUpstream.calls), (200, 1))
        self.assertAlmostEqual(batches.spent(self.con, b), 0.02)
        code, d = self.post(f"{b}:judge", {**body, "messages": [{"role": "user", "content": "two"}]})
        self.assertEqual(code, 200)                                 # 0.02 + est 0.02 fits in 0.05
        code, d = self.post(f"{b}:judge", {**body, "messages": [{"role": "user", "content": "three"}]})
        self.assertEqual(code, 402)                                 # 0.04 + 0.02 > 0.05: refused, batch paused
        self.assertIn("reins batch approve", d["error"]["message"])
        self.assertEqual(batches.get(self.con, b)["status"], "paused")
        self.assertTrue(self.con.execute("SELECT 1 FROM notification WHERE key LIKE 'cap:%'").fetchone())
        code, d = self.post(f"{b}:judge", {**body, "stream": True})
        self.assertEqual(code, 409)                                 # paused now; and streaming would be 400

    def registry_fds(self) -> int:
        n = 0
        for fd in os.listdir("/proc/self/fd"):
            try:
                n += os.readlink(f"/proc/self/fd/{fd}").startswith(str(self.tmp))
            except OSError:
                pass
        return n

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "counts fds through /proc")
    def test_requests_do_not_leak_registry_fds(self):
        if type(self) is not Gateway:
            self.skipTest("the provider subclasses share this server code")
        # incident 2026-10-14: every request thread opened a registry connection and none was closed; at 986 of 1024
        # fds every request failed with EMFILE and 40 judge workers lost their answers after 4 retries.
        # SQLite keeps a closed connection's fd for reuse while other connections hold locks on the file, so the
        # count is bounded by how many requests run at once, never by how many were served.
        b = self.open(["judge:paid"], cap=50.0)
        batches.stage_start(self.con, b, "judge")
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        before, workers, codes = self.registry_fds(), 40, []

        def one(i):
            tok = "nope" if i % 7 == 0 else f"{b}:judge"           # refused, forwarded and cached requests alike
            try:
                codes.append(self.post(tok, {**body, "messages": [{"role": "user", "content": str(i % 10)}]})[0])
            except OSError as e:                                    # connection reset: the listen backlog overflowed
                codes.append(repr(e))
        for wave in range(10):
            ts = [threading.Thread(target=one, args=(wave * workers + i,)) for i in range(workers)]
            [t.start() for t in ts]; [t.join() for t in ts]
        time.sleep(0.3)                                             # the last handler threads are closing
        self.assertEqual(sorted(set(map(str, codes))), ["200", "401"])
        self.assertLessEqual(self.registry_fds(), before + workers, f"{len(codes)} requests left registry fds open")


class Pricing(Base):
    def test_billed_terms_cache_hits_and_offpeak(self):
        from reins import gateway
        spend.set_price(self.con, "ds", 0.30, 1.20, "published", cached_input_per_m=0.006, offpeak="16:30-00:30",
                        offpeak_factor=0.5)
        u = {"prompt_tokens": 1_000_000, "completion_tokens": 100_000, "prompt_cache_hit_tokens": 600_000}
        peak, src = gateway.cost_of(self.con, "ds", u, at="2026-11-10T10:00:00+00:00")
        self.assertEqual(src, "table")
        self.assertAlmostEqual(peak, 0.4 * 0.30 + 0.6 * 0.006 + 0.1 * 1.20)      # 0.2436
        off, _ = gateway.cost_of(self.con, "ds", u, at="2026-11-10T23:59:00+00:00")
        self.assertAlmostEqual(off, peak / 2)
        self.assertAlmostEqual(gateway.cost_of(self.con, "ds", u, at="2026-11-11T00:29:00+00:00")[0], peak / 2)
        self.assertAlmostEqual(gateway.cost_of(self.con, "ds", u, at="2026-11-11T00:30:00+00:00")[0], peak)
        # OpenAI-style cached tokens; a model without a cache price bills them as input
        self.assertEqual(spend.cached_tokens({"prompt_tokens_details": {"cached_tokens": 7}}), 7)
        spend.set_price(self.con, "plain", 1.0, 2.0)
        self.assertAlmostEqual(gateway.cost_of(self.con, "plain", u, at="2026-11-10T23:00:00+00:00")[0], 1.0 + 0.2)
        with self.assertRaises(ReinsError):
            spend.set_price(self.con, "x", 1, 1, offpeak="16:30-00:30")             # window without its factor

    def test_reconcile_to_balance_drop(self):
        b = self.open(["judge:paid"], cap=50.0)
        batches.stage_start(self.con, b, "judge")
        for _ in range(4):
            r = spend.reserve(self.con, b, "judge", 0.01)
            spend.settle(self.con, r, provider="deepseek", model="ds", amount=1.0, priced="table", tokens_in=1,
                         tokens_out=1, cache_hit=False, request_sha="s", http_status=200)
        day, end = "2026-01-05", "2026-01-06"
        self.con.execute("UPDATE spend SET at=?", (f"{day}T00:30:00",))
        for at, bal in (("00:00", 10.0), ("01:00", 8.0), ("02:00", 40.0), ("03:00", 39.0)):     # 2 + 1 used, +32 top-up
            self.con.execute("INSERT INTO balance_sample (at, provider, balance) VALUES (?,?,?)",
                             (f"{day}T{at}:00", "deepseek", bal))
        self.con.commit()
        with self.assertRaises(ReinsError):                                         # window not over yet
            spend.reconcile(self.con, "deepseek", day, "2999-01-01", "d")
        with self.assertRaises(ReinsError):                                         # no reason
            spend.reconcile(self.con, "deepseek", day, end, " ")
        r = spend.reconcile(self.con, "deepseek", day, end, "d")
        self.assertEqual((r["booked_usd"], r["balance_drop_usd"], r["applied"]), (4.0, 3.0, False))
        spend.reconcile(self.con, "deepseek", day, end, "decision 2", apply=True)
        self.assertAlmostEqual(batches.spent(self.con, b), 3.0)

    def test_reprice_default_rows_by_decision(self):
        b = self.open(["judge:paid"], cap=50.0)
        batches.stage_start(self.con, b, "judge")
        (pi, po), src = spend.price(self.con, "ds")
        self.assertEqual(src, "default")
        for _ in range(2):
            r = spend.reserve(self.con, b, "judge", 0.01)
            spend.settle(self.con, r, provider="deepseek", model="ds", amount=1_000_000 * pi / 1e6 + 100_000 * po / 1e6,
                         priced="default", tokens_in=1_000_000, tokens_out=100_000, cache_hit=False, request_sha="s", http_status=200)
        self.assertIn("warning", spend.summary(self.con, b))
        with self.assertRaises(ReinsError):                      # no price yet
            spend.reprice(self.con, "ds", "decision 1")
        spend.set_price(self.con, "ds", 0.30, 1.20, "published")
        with self.assertRaises(ReinsError):                      # no reason
            spend.reprice(self.con, "ds", " ")
        r = spend.reprice(self.con, "ds", "decision 1", b)
        self.assertEqual((r["rows"], r["old_usd"], r["new_usd"]), (2, 6.4, 0.84))
        self.assertAlmostEqual(batches.spent(self.con, b), 0.84)
        self.assertNotIn("warning", spend.summary(self.con, b))
        self.assertEqual(self.con.execute("SELECT why FROM spend_reprice").fetchone()[0], "decision 1")

    def test_preflight_flags_unpriced_models(self):
        from reins import preflight
        cfg = {"models": {"judge": {"provider": "openrouter", "id": "g"}, "cls": {"provider": "deepseek", "id": "ds"},
                          "local": {"provider": "local", "id": "qwen"}}}
        (self.tmp / "config.toml").write_text('[providers.deepseek]\nbase = "http://x"\n')
        name, ok, detail = preflight.models_priced(cfg)[0]
        self.assertFalse(ok); self.assertIn("cls=ds", detail); self.assertNotIn("judge", detail)
        spend.set_price(self.con, "ds", 0.30, 1.20)
        self.assertTrue(preflight.models_priced(cfg)[0][1])


class StageChecks(Base):
    def test_failed_check_fails_the_stage_not_done(self):
        # incident 2026-10-10: check closed done=1839 while the judges answered 1577/1745 and the recheck 0/399
        b = self.open(["check"])
        batches.stage_start(self.con, b, "check")
        batches.mark(self.con, b, "check", [(c, "done", None) for c in ("101", "102", "103")])
        led = batches.stage_end(self.con, b, "check", [("judge answered every open case", False, "1/3"),
                                                       ("lane per case", True, "3/3")])
        self.assertEqual(led["status"], "failed")
        st = self.con.execute("SELECT status, note FROM batch_stage WHERE batch_id=?", (b,)).fetchone()
        self.assertEqual(st["status"], "failed"); self.assertIn("1/3", st["note"])
        self.assertNotEqual(batches.get(self.con, b)["status"], "done")
        self.assertTrue(self.con.execute("SELECT 1 FROM notification WHERE key=?", (f"stage_failed:{b}:check",)).fetchone())
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM stage_check WHERE batch_id=?", (b,)).fetchone()[0], 2)
        batches.stage_start(self.con, b, "check")                  # gap filled: the stage runs again
        batches.mark(self.con, b, "check", [(c, "done", None) for c in ("101", "102", "103")])
        self.assertEqual(batches.stage_end(self.con, b, "check", [("judge answered every open case", True, "3/3")])["status"], "done")
        self.assertEqual(batches.get(self.con, b)["status"], "done")

    def test_checks_file_and_cli_exit(self):
        b = self.open(["check"])
        batches.stage_start(self.con, b, "check")
        batches.mark(self.con, b, "check", [(c, "done", None) for c in ("101", "102", "103")])
        f = self.tmp / "checks.tsv"
        f.write_text("check\tok\tdetail\nlane per case\tok\t3/3\nrecheck answered\tFAIL\t0/399\n")
        self.assertEqual([c[1] for c in batches.read_checks(f)], [True, False])
        r = subprocess.run([str(REPO_ROOT / "bin" / "reins"), "batch", "stage-end", b, "check", "--checks", str(f)],
                           capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr); self.assertIn("recheck answered", r.stderr)


class Runner(Base):
    def wait(self, pred, secs=20):
        t0 = time.time()
        while time.time() - t0 < secs:
            if pred():
                return True
            time.sleep(0.3)
        return False

    def test_run_marks_and_ends_stage(self):
        b = self.open(["ocr"])
        cmd = ["python3", "-m", "reins", "batch", "mark", b, "ocr", "--file", str(self.tmp / "marks.tsv")]
        (self.tmp / "marks.tsv").write_text("case_id\tstatus\treason\n101\tdone\t\n102\tdone\t\n103\tskipped\tno scans\n")
        res = runner.start(self.con, b, "ocr", cmd, self.tmp)
        self.assertTrue(self.wait(lambda: batches.get(self.con, b)["status"] == "done"), Path(res["log"]).read_text())
        self.assertEqual(self.con.execute("SELECT state, exit_code FROM process").fetchone()[:], ("exited", 0))

    def test_failure_pauses_and_notifies_after_retries(self):
        b = self.open(["ocr"])
        res = runner.start(self.con, b, "ocr", ["sh", "-c", "exit 3"], self.tmp, retries=0)
        self.assertTrue(self.wait(lambda: batches.get(self.con, b)["status"] == "paused"))
        self.assertIn("exited 3", batches.get(self.con, b)["status_reason"])
        self.assertTrue(self.con.execute("SELECT 1 FROM notification WHERE key LIKE 'failed:%'").fetchone())

    def test_pause_resume_stop(self):
        b = self.open(["ocr"])
        runner.start(self.con, b, "ocr", ["sh", "-c", "sleep 30"], self.tmp, retries=3)
        self.assertTrue(self.wait(lambda: runner.live_processes(self.con, b)))
        pgid = runner.live_processes(self.con, b)[0]["pgid"]
        runner.ctl(self.con, "pause", b)
        self.assertEqual(batches.get(self.con, b)["status"], "paused")
        state = lambda: Path(f"/proc/{pgid}/status").read_text().split("State:")[1][:4]        # noqa: E731
        # SIGSTOP arrives asynchronously: right after the pause a group just started can still read R (2026-11-09:
        # 1 run in 5 under load, and a gate run while the machine was busy)
        self.assertTrue(self.wait(lambda: "T" in state(), secs=2), state())
        runner.ctl(self.con, "resume", b)
        self.assertEqual(batches.get(self.con, b)["status"], "running")
        runner.ctl(self.con, "stop", b)
        self.assertTrue(self.wait(lambda: self.con.execute("SELECT state FROM process").fetchone()[0] == "stopped"))
        time.sleep(1)                                               # the supervisor must not retry a stopped run
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM process").fetchone()[0], 1)

    def test_run_in_own_systemd_scope(self):
        # 2026-12-06: runs started from a Claude session lived in the desktop app's scope; stopping that scope kills
        # every process in it. Now each supervisor gets reins.slice/reins-run-<batch>-<stage>-<ms>.scope
        if not runner.scope_prefix("reins-run-probe.scope", "probe", dict(os.environ)):
            self.skipTest("no systemd user manager here")
        b = self.open(["ocr"])
        out, esc = self.tmp / "env.txt", self.tmp / "escaped.pid"
        # $REINS_BATCH must reach the command's own shell untouched (systemd-run expands $VAR unless told not to);
        # the setsid child leaves the process group: only the scope can stop it
        cmd = ["sh", "-c", f'echo "$REINS_BATCH" > {out}; setsid sleep 61 & echo $! > {esc}; sleep 30']
        res = runner.start(self.con, b, "ocr", cmd, self.tmp, retries=3)
        self.assertTrue(res["scope"].startswith("reins-run-") and res["scope"].endswith(".scope"), res)
        self.assertTrue(self.wait(lambda: runner.live_processes(self.con, b) and esc.exists() and esc.read_text().strip()))
        p = runner.live_processes(self.con, b)[0]
        self.assertEqual(p["scope"], res["scope"])
        self.assertEqual(runner.unit_of(p["supervisor_pid"]), res["scope"])
        self.assertEqual(runner.unit_of(p["pgid"]), res["scope"])
        self.assertIn(f"/{runner.SCOPE_SLICE}/", Path(f"/proc/{p['supervisor_pid']}/cgroup").read_text())
        self.assertEqual(out.read_text().strip(), b)
        escaped = int(esc.read_text())
        self.assertTrue(runner._alive(escaped))
        runner.ctl(self.con, "pause", b)
        runner.ctl(self.con, "resume", b)
        self.assertEqual(batches.get(self.con, b)["status"], "running")
        msg = runner.ctl(self.con, "stop", b)
        self.assertIn("1 scope(s)", msg)
        self.assertTrue(self.wait(lambda: not runner._alive(escaped), secs=10), "the setsid child outlived ctl stop")
        r = subprocess.run(["systemctl", "--user", "is-active", res["scope"]], capture_output=True, text=True)
        self.assertNotEqual(r.stdout.strip(), "active")
        self.assertEqual(self.con.execute("SELECT state FROM process").fetchone()[0], "stopped")

    def test_no_scope_when_off(self):
        os.environ["REINS_RUN_SCOPE"] = "0"
        try:
            b = self.open(["ocr"])
            res = runner.start(self.con, b, "ocr", ["sh", "-c", "sleep 30"], self.tmp, retries=0)
            self.assertIsNone(res["scope"])
            self.assertTrue(self.wait(lambda: runner.live_processes(self.con, b)))
            self.assertIsNone(runner.live_processes(self.con, b)[0]["scope"])
            self.assertEqual(runner.ctl(self.con, "stop", b), "stopped 1 process group(s)")
        finally:
            del os.environ["REINS_RUN_SCOPE"]

    def test_scope_names_and_stop_only_own(self):
        n = runner.scope_name("nottingham-wp5-intake-20261206-3", runner.SELF)
        self.assertRegex(n, r"^reins-run-nottingham-wp5-intake-20261206-3-self-\d+\.scope$")
        self.assertRegex(runner.scope_name("b 1/x", "a*b"), r"^reins-run-b_1_x-a_b-\d+\.scope$")
        self.assertFalse(runner.stop_scope("app-com.anthropic.Claude-464257.scope"))   # never the desktop app's own
        self.assertFalse(runner.stop_scope(None))
        self.assertEqual(runner.scope_prefix("reins-run-x.scope", "x", {"PATH": "/nonexistent"}), [])

    def test_fork_cannot_control(self):
        b = self.open(["ocr"])
        os.environ["REINS_SESSION"] = "sess-B"
        with self.assertRaises(ReinsError):
            runner.ctl(self.con, "pause", b)


class Watchdog(Base):
    def test_stall_and_lost(self):
        (self.tmp / "config.toml").write_text("stall_minutes = 0\n")
        b = self.open(["ocr"])
        batches.stage_start(self.con, b, "ocr")
        self.con.execute("INSERT INTO process (batch_id, stage, pgid, supervisor_pid, cmd, cwd, log_path, state, started)"
                         " VALUES (?, 'ocr', 999999, 999998, 'x', '/', '/dev/null', 'running', '2026-01-01T00:00:00')", (b,))
        found = watchdog.check_batches(self.con, {**{"stall_minutes": 0, "gateway_port": 1}})
        self.assertTrue(any("lost" in f for f in found) and any("stalled" in f for f in found), found)
        self.assertEqual(self.con.execute("SELECT state FROM process").fetchone()[0], "lost")


class Dev(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)
        run("init", "-q", "-b", "main"); run("config", "user.email", "t@t"); run("config", "user.name", "t")
        (self.repo / "reins.toml").write_text(
            'project = "e2e-plan-extract"\n[dev]\ngate = "python3 gate.py"\n[modules.judge]\nabout = "judges"\nfiles = ["judge/*"]\n')
        (self.repo / "gate.py").write_text(
            "import json, os\n"
            "json.dump({'benchmark': 'bench-t-v1', 'tiers': 'judges', 'stages_covered': 'judges', 'missed_error': int(open('miss').read()),"
            " 'review_load': 90, 'base_missed_error': 0, 'base_review_load': 96}, open(os.environ['REINS_GATE_OUT'], 'w'))\n")
        (self.repo / "miss").write_text("0")
        (self.repo / "judge").mkdir(); (self.repo / "judge" / "a.py").write_text("x = 1\n")
        run("add", "-A"); run("commit", "-q", "-m", "init")

    def test_start_finish_release(self):
        b = self.open(["judge"], type_="experiment")
        r = dev.start(self.con, self.repo, "judge", "veto", "gemini doubt is never overruled", from_batch=b, cases=["101", "102"])
        wt = Path(r["worktree"])
        self.assertTrue(wt.is_dir() and r["version"].startswith("judge-veto-"))
        self.assertEqual(json.loads(modules.get(self.con, r["version"])["pins"])["pilot_cases"], ["101", "102"])
        with self.assertRaises(ReinsError):                        # pilot cases must belong to the batch
            dev.start(self.con, self.repo, "judge", "x", "a test version that does x", from_batch=b, cases=["999"])
        (wt / "judge" / "a.py").write_text("x = 2\n")
        subprocess.run(["git", "-C", str(wt), "commit", "-qam", "change"], check=True)
        # red gate: not merged
        (wt / "miss").write_text("1"); subprocess.run(["git", "-C", str(wt), "commit", "-qam", "miss"], check=True)
        with self.assertRaises(ReinsError) as e:
            dev.finish(self.con, r["version"])
        self.assertIn("gate red", str(e.exception))
        (wt / "miss").write_text("0"); subprocess.run(["git", "-C", str(wt), "commit", "-qam", "fix"], check=True)
        out = dev.finish(self.con, r["version"])
        self.assertEqual(modules.get(self.con, r["version"])["status"], "released")
        self.assertIn("gate green", out["evidence"])
        self.assertFalse(wt.exists())
        self.assertEqual((self.repo / "judge" / "a.py").read_text(), "x = 2\n")
        rel = dev.release(self.con, self.repo, "first")
        self.assertTrue(rel["name"].startswith("rel-e2e-plan-extract-") and Path(rel["worktree"]).is_dir())
        self.assertEqual(rel["versions"], [r["version"]])
        self.assertFalse(os.access(Path(rel["worktree"]) / "judge" / "a.py", os.W_OK))

    def test_finish_pushes_and_cli_resolves_the_main_repo_from_a_candidate(self):
        from reins.cli import project_root
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)
        g("remote", "add", "origin", str(remote)); g("push", "-q", "origin", "main")
        (self.repo / "reins.toml").write_text((self.repo / "reins.toml").read_text().replace('[dev]\n', '[dev]\npush = "origin"\n'))
        g("commit", "-qam", "push after finish")
        r = dev.start(self.con, self.repo, "judge", "push", "publish the merge to the remote")
        wt = Path(r["worktree"])
        self.assertEqual(project_root(wt / "judge"), self.repo)              # a candidate maps to its project
        (wt / "judge" / "a.py").write_text("x = 3\n")
        subprocess.run(["git", "-C", str(wt), "commit", "-qam", "change"], check=True)
        out = dev.finish(self.con, r["version"])
        self.assertIn("pushed to origin", out["evidence"])
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "main"], capture_output=True, text=True).stdout
        pushed = subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "main"], capture_output=True, text=True).stdout
        self.assertEqual(head, pushed)

    def test_release_pushes_tags_sync_catches_up_and_a_failed_push_is_a_notice(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)
        rr = lambda *a: subprocess.run(["git", "--git-dir", str(remote), *a], capture_output=True, text=True).stdout.strip()
        g("remote", "add", "origin", str(remote)); g("push", "-q", "origin", "main")
        self.assertIsNone(dev.sync(self.con, self.repo)["remote"])               # no [dev] push: nothing is pushed
        g("commit", "-q", "--allow-empty", "-m", "merged while push was off")       # the remote falls behind
        self.assertNotEqual(rr("rev-parse", "main"), subprocess.run(["git", "-C", str(self.repo), "rev-parse", "main"],
                                                                    capture_output=True, text=True).stdout.strip())
        (self.repo / "reins.toml").write_text((self.repo / "reins.toml").read_text().replace('[dev]\n', '[dev]\npush = "origin"\n'))
        g("commit", "-qam", "push on")
        rel = dev.release(self.con, self.repo, "first")
        self.assertTrue(rel["pushed"]["ok"])
        self.assertEqual(rr("tag", "-l"), rel["name"])                           # the release tag is on the remote
        local = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "main"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(rr("rev-parse", "main"), local)                          # and main caught up
        g("tag", "-a", "rel-e2e-plan-extract-20000101-1", "-m", "made by hand")
        self.assertTrue(dev.sync(self.con, self.repo)["ok"])
        self.assertIn("rel-e2e-plan-extract-20000101-1", rr("tag", "-l").split())
        # the remote moved on without us: never forced, an action notice instead
        other = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(remote), str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
                        "-m", "someone else"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)
        g("commit", "-q", "--allow-empty", "-m", "ours")
        r = dev.sync(self.con, self.repo)
        self.assertFalse(r["ok"])
        n = self.con.execute("SELECT title FROM notification WHERE key='push:e2e-plan-extract'").fetchall()
        self.assertEqual(len(n), 1)
        self.assertIn("push to origin failed", n[0][0])

    def test_overlap_counts_only_the_same_project(self):
        other = self.tmp / "other"; other.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(other), *a], check=True, capture_output=True)
        run("init", "-q", "-b", "main"); run("config", "user.email", "t@t"); run("config", "user.name", "t")
        (other / "reins.toml").write_text('project = "other"\n[dev]\ngate = "true"\n[modules.cfg]\nabout = "project settings"\nfiles = ["reins.toml"]\n')
        run("add", "-A"); run("commit", "-qm", "init")
        (self.repo / "reins.toml").write_text((self.repo / "reins.toml").read_text() + '[modules.ctl]\nabout = "project settings"\nfiles = ["reins.toml"]\n')
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qam", "ctl module"], check=True)
        dev.start(self.con, other, "cfg", "a", "change the other project settings")
        r = dev.start(self.con, self.repo, "ctl", "b", "change this project settings")   # same file name, other repo
        self.assertFalse(r["warnings"])

    def test_other_sessions_worktree_is_refused(self):
        r = dev.start(self.con, self.repo, "judge", "a", "a test version that does a")
        os.environ["REINS_SESSION"] = "sess-B"
        with self.assertRaises(ReinsError):
            dev.finish(self.con, r["version"])


class Small(Base):
    def test_gate_record(self):
        v = modules.new(self.con, "judge", "x", "a test version that does t", self.tmp)
        g = gate.record(self.con, v, benchmark="bench-t-v1", tiers="judges", stages_covered="judges", missed_error=1,
                        review_load=50, base_missed_error=0, base_review_load=96)
        self.assertEqual(g["status"], "red")                        # fewer reviews never excuses one more missed error
        with self.assertRaises(ReinsError):
            gate.record(self.con, v, benchmark="eval359", tiers="x", stages_covered="x", missed_error=0, review_load=0,
                        base_missed_error=0, base_review_load=0)

    def test_decisions(self):
        a = decisions.add(self.con, "sol-pro has zero missed errors", "one run, window input", "assistant")
        b = decisions.add(self.con, "sol-pro misses 162257 with whole-plan input", "bench-t-v1 run 2", "user", supersedes=a)
        act = decisions.list_(self.con)
        self.assertEqual([d["id"] for d in act], [b])
        self.assertEqual(decisions.list_(self.con, all_=True)[0]["superseded_by"], b)

    def test_rules_diff(self):
        old = self.tmp / "old.csv"; new = self.tmp / "new.csv"
        old.write_text("case_id,lane\n1,auto_accept\n2,auto_accept\n3,review\n")
        new.write_text("case_id,lane\n1,auto_accept\n2,review\n3,review\n4,review\n")
        d = rules.diff(old, new)
        self.assertEqual([(m["from"], m["to"], m["n"]) for m in d["moves"]],
                         [("(absent)", "review", 1), ("auto_accept", "review", 1)])
        (self.tmp / "rules.toml").write_text('[[rule]]\nid="a"\nlane="review"\nwhen="no plan_image"\nevidence="e"\ndecided="2026-10-05"\nby="user"\n')
        self.assertIn("no plan_image", rules.describe(rules.load(self.tmp / "rules.toml")))
        (self.tmp / "bad.toml").write_text('[[rule]]\nid="a"\nlane="review"\n')
        with self.assertRaises(ReinsError):
            rules.load(self.tmp / "bad.toml")


if __name__ == "__main__":
    unittest.main()


class Drift(Gateway):
    def test_drift_batch_bypasses_cache(self):
        b = self.open(["judge:paid"], cap=1.0)
        batches.stage_start(self.con, b, "judge")
        body = {"model": "m", "messages": [{"role": "user", "content": "same"}]}
        self.post(f"{b}:judge", body); self.post(f"{b}:judge", body)
        self.assertEqual(FakeUpstream.calls, 1)                   # second is a cache hit
        d = batches.open_(self.con, project="e2e-plan-extract", scope="sheffield-wp3", type_="drift",
                          purpose="weekly drift", case_file=self.cases, stages=[batches.parse_stage_spec("judge:paid")], spend_cap=1.0)
        batches.stage_start(self.con, d, "judge")
        self.post(f"{d}:judge", body); self.post(f"{d}:judge", body)
        self.assertEqual(FakeUpstream.calls, 3)                   # drift asks the live model every time


class Providers(Gateway):
    def test_batch_token_uses_running_stage_and_deepseek_route(self):
        b = self.open(["ocr", "judge:paid"], cap=1.0)
        batches.stage_start(self.con, b, "ocr")
        batches.mark(self.con, b, "ocr", [(c, "done", None) for c in ("101", "102", "103")])
        batches.stage_end(self.con, b, "ocr")
        batches.stage_start(self.con, b, "judge")
        code, d = self.post(b, {"model": "m", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(code, 200)
        self.assertEqual(self.con.execute("SELECT stage FROM spend").fetchone()[0], "judge")
        self.write_providers(deepseek=self.upstream)                 # fake upstream answers both
        self.gw.KEYS["deepseek"] = "REALKEY"
        def ask():
            req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}/p/deepseek/v1/chat/completions",
                                         data=json.dumps({"model": "deepseek-chat", "messages": []}).encode(),
                                         headers={"Authorization": f"Bearer {b}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        # incident 2026-10-10: deepseek reports no cost and the model had no price -> booked at a default 7x too high.
        # Now: refused before any upstream call, batch paused, someone told
        calls = FakeUpstream.calls
        code, d = ask()
        self.assertEqual(code, 409); self.assertIn("reins spend price deepseek-chat", d["error"]["message"])
        self.assertEqual((FakeUpstream.calls, batches.get(self.con, b)["status"]), (calls, "paused"))
        self.assertTrue(self.con.execute("SELECT 1 FROM notification WHERE key='unpriced:deepseek-chat'").fetchone())
        spend.set_price(self.con, "deepseek-chat", 0.30, 1.20, "test")
        batches.set_status(self.con, b, "running", "price set")
        code, d = ask()
        self.assertEqual(code, 200)
        self.assertEqual(self.con.execute("SELECT provider FROM spend ORDER BY id DESC LIMIT 1").fetchone()[0], "deepseek")

    def test_identical_requests_in_flight_are_paid_once(self):
        b = self.open(["judge:paid"], cap=1.0)
        batches.stage_start(self.con, b, "judge")
        FakeUpstream.delay = 1.0
        body = {"model": "m", "messages": [{"role": "user", "content": "same"}]}
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.post(f"{b}:judge", body))) for _ in range(3)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual([c for c, _ in out], [200, 200, 200])
        self.assertEqual(FakeUpstream.calls, 1)
        self.assertAlmostEqual(batches.spent(self.con, b), 0.02)


class SelfStaged(Runner):
    def test_command_drives_stages(self):
        b = self.open(["prepare", "work"])
        R = str(REPO_ROOT / "bin" / "reins")
        script = (f"{R} batch stage-start {b} prepare && {R} batch mark {b} prepare --file {self.tmp}/m.tsv && "
                  f"{R} batch stage-end {b} prepare && {R} batch stage-start {b} work && "
                  f"{R} batch mark {b} work --file {self.tmp}/m.tsv && {R} batch stage-end {b} work")
        (self.tmp / "m.tsv").write_text("case_id\tstatus\treason\n101\tdone\t\n102\tdone\t\n103\tskipped\tno scans\n")
        res = runner.start(self.con, b, runner.SELF, ["sh", "-c", script], self.tmp)
        self.assertTrue(self.wait(lambda: batches.get(self.con, b)["status"] == "done"), Path(res["log"]).read_text())
        # the supervisor writes the status, then the notification: wait for both
        self.assertTrue(self.wait(lambda: self.con.execute("SELECT 1 FROM notification WHERE key=?", (f"done:{b}",)).fetchone()))


class FakeGoogle(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        FakeGoogle.seen.append(self.path)
        out = json.dumps({"status": "OK", "results": [{"formatted_address": "1 X St", "geometry": {"location": {"lat": 53.4, "lng": -1.5}, "location_type": "ROOFTOP"}}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)


class GoogleMaps(Gateway):
    def test_geocode_through_gateway_is_counted_and_priced(self):
        fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeGoogle)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        self.write_providers(google_maps=f"http://127.0.0.1:{fake.server_port}")
        self.gw.KEYS["google_maps"] = "GKEY"
        b = self.open(["georef:paid"], cap=1.0)
        batches.stage_start(self.con, b, "georef")
        url = f"http://127.0.0.1:{self.srv.server_port}/p/google_maps/maps/api/geocode/json?address=1+X+St&region=uk&key={b}"
        with urllib.request.urlopen(url, timeout=10) as r:
            d = json.loads(r.read())
        self.assertEqual(d["status"], "OK")
        self.assertIn("key=GKEY", FakeGoogle.seen[-1])                     # the real key, never the token
        row = self.con.execute("SELECT provider, model, amount, priced FROM spend ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(tuple(row), ("google", "geocode", 0.005, "table"))
        with urllib.request.urlopen(url, timeout=10):
            pass
        self.assertEqual(len(FakeGoogle.seen), 1)                          # identical request: cache
        fake.shutdown()


class Pool(Base):
    def test_pool_limits_approval_and_spend(self):
        (self.tmp / "config.toml").write_text('[pool]\ndaily_cap = 1.0\nhourly_cap = 0.5\nweekly_cap = 5.0\nmax_batch_cap = 0.8\nper_session_daily_cap = 0.6\n')
        b = self.open(["judge:paid"])
        batches.approve_spend(self.con, b, 0.7)                    # caps are ceilings (2026-11-02): no max_batch_cap,
        b2 = self.open(["judge:paid"])                             # no reservation of other batches' caps
        batches.approve_spend(self.con, b2, 0.5)
        batches.stage_start(self.con, b, "judge")
        r = spend.reserve(self.con, b, "judge", 0.3)
        spend.settle(self.con, r, provider="openrouter", model="m", amount=0.3, priced="provider", tokens_in=1, tokens_out=1,
                     cache_hit=False, request_sha="a", http_status=200)
        with self.assertRaises(spend.CapReached) as e:              # 0.3 + 0.3 > hourly 0.5, though the batch cap (0.7) allows it
            spend.reserve(self.con, b, "judge", 0.3)
        self.assertIn("hourly", str(e.exception))
        u = spend.pool_usage(self.con)
        self.assertAlmostEqual(u["today"], 0.3)


class Issues(Dev):
    def test_run_finds_problem_dev_fixes_opener_told(self):
        from reins import issues
        b = self.open(["judge"], type_="experiment")
        os.environ["REINS_SESSION"] = "ops-session"
        i = issues.open_(self.con, b, ["101", "103"], "polygon lands in the next town", stage="judge")
        with self.assertRaises(ReinsError):
            issues.open_(self.con, b, ["999"], "not a member case here")
        os.environ["REINS_SESSION"] = "dev-session"
        r = dev.start(self.con, self.repo, "judge", "town", "reject a geocode outside the town", issue=i)
        self.assertEqual(r["pilot_cases"], ["101", "103"])                     # the issue's cases are the pilot set
        self.assertEqual(issues.get(self.con, i)["status"], "in_progress")
        (Path(r["worktree"]) / "judge" / "a.py").write_text("x = 3\n")
        subprocess.run(["git", "-C", r["worktree"], "commit", "-qam", "fix"], check=True)
        dev.finish(self.con, r["version"])
        self.assertEqual(issues.get(self.con, i)["status"], "fixed")
        n = self.con.execute("SELECT body FROM notification WHERE key=?", (f"issue_fixed:{i}",)).fetchone()
        self.assertIn(r["version"], n[0]); self.assertIn(b, n[0])             # the opener is told what to resume with
        with self.assertRaises(ReinsError):
            issues.verify(self.con, 999, "user")
        issues.verify(self.con, i, "user", "111055 now 90 m from the plan")
        self.assertEqual(issues.get(self.con, i)["status"], "verified")
        self.assertEqual(issues.list_(self.con), [])                            # verified issues are off the open list

    def test_issues_from_review(self):
        from reins import issues, review
        b = self.open(["check"], type_="experiment")
        batches.stage_start(self.con, b, "check")
        tax = {"version": 1, "error_types": ["location", "polygon"], "unsure_needs_note": True}
        review.record(self.con, b, [
            {"case_id": "101", "reviewer": "Maggie", "action": "verdict", "verdict": "wrong", "error_type": "location"},
            {"case_id": "102", "reviewer": "Maggie", "action": "verdict", "verdict": "wrong", "error_type": "polygon"},
            {"case_id": "103", "reviewer": "Yishan", "action": "verdict", "verdict": "correct"}], tax)
        ids = issues.from_review(self.con, b)
        self.assertEqual(len(ids), 2)
        self.assertEqual(issues.from_review(self.con, b), [])                  # already covered
