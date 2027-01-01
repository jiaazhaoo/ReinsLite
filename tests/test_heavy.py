"""One gate at a time on this machine; registered heavy jobs pause during a gate and resume after (2026-12-21)."""
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path


def state(pid):
    return Path(f"/proc/{pid}/stat").read_text().split(")")[1].split()[0]


def stopped(pid, within=10.0):
    """The process state once it shows as stopped ("T"), or what it is after `within` seconds. A stop signal is acted on
    when the process is next scheduled; on a busy machine that is not at once, above all right after a SIGCONT (the job
    of a gate that was killed is resumed and stopped again in one go): read at once, it still showed "R"."""
    t0 = time.time()
    while state(pid) != "T" and time.time() - t0 < within:
        time.sleep(0.02)
    return state(pid)


class Heavy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_home = os.environ.get("REINS_HOME")
        os.environ["REINS_HOME"] = self.tmp.name
        from reins import heavy
        self.h = heavy
        import signal
        self.job = subprocess.Popen(["sleep", "60"], start_new_session=True,
                                    preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))

    def tearDown(self):
        self.job.kill(); self.job.wait()
        if self.old_home is None:
            os.environ.pop("REINS_HOME", None)
        else:
            os.environ["REINS_HOME"] = self.old_home
        self.tmp.cleanup()

    def test_paused_during_turn_and_resumed_after(self):
        self.h.add(self.job.pid, "test job")
        with self.h.turn("t1", say=lambda m: None):
            self.assertEqual(stopped(self.job.pid), "T")
        self.assertIn(state(self.job.pid), ("S", "R"))

    def test_resumed_when_the_gate_fails(self):
        self.h.add(self.job.pid, "test job")
        with self.assertRaises(RuntimeError):
            with self.h.turn("t1", say=lambda m: None):
                raise RuntimeError("gate red")
        self.assertIn(state(self.job.pid), ("S", "R"))

    def test_left_paused_is_resumed_by_next_turn(self):
        self.h.add(self.job.pid, "test job")
        self.h.pause("killed gate")                    # a gate killed hard: never resumed
        self.assertEqual(stopped(self.job.pid), "T")
        with self.h.turn("t2", say=lambda m: None):
            self.assertEqual(stopped(self.job.pid), "T")
        self.assertIn(state(self.job.pid), ("S", "R"))

    def test_second_gate_waits_and_says_who(self):
        said, order = [], []
        def second():
            with self.h.turn("second", say=said.append):
                order.append("second")
        with self.h.turn("first", say=lambda m: None):
            t = threading.Thread(target=second); t.start()
            time.sleep(1.5)
            order.append("first ends")
        t.join(20)
        self.assertEqual(order, ["first ends", "second"])
        self.assertTrue(any("first" in m and "waiting" in m for m in said), said)

    def test_ended_jobs_drop_out_and_why_is_required(self):
        with self.assertRaises(ValueError):
            self.h.add(self.job.pid, " ")
        self.h.add(self.job.pid, "x")
        self.job.kill(); self.job.wait()
        self.assertEqual(self.h.jobs(), [])
        self.job = subprocess.Popen(["sleep", "1"])

    def test_a_job_that_dies_on_sighup_is_refused(self):
        p = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            with self.assertRaises(ValueError):
                self.h.add(p.pid, "x")
        finally:
            p.kill(); p.wait()

    def test_run_survives_a_pause_and_its_parent(self):
        log = os.path.join(self.tmp.name, "job.log")
        rec = self.h.run(["sleep", "30"], "detached job", log)
        pid = rec["pid"]
        try:
            self.h.pause("gate")
            self.assertEqual(stopped(pid), "T")
            os.killpg(rec["pgid"], 1)                  # what the kernel sends an orphaned stopped group
            time.sleep(0.3)
            self.assertEqual(stopped(pid), "T")          # still there: SIGHUP is ignored
            self.h.resume_left()
            self.assertIn(state(pid), ("S", "R"))
        finally:
            os.kill(pid, 9)


if __name__ == "__main__":
    unittest.main()
