"""Provider bills pulled day by day: a second pull of the same day replaces the first (a settled bill never adds
twice), a day a hand import already covers is left alone, a provider that fails does not stop the others, and a
RunPod pod is linked to the batch whose records name it."""
from __future__ import annotations

import csv
import os
import tempfile
import unittest
from pathlib import Path

from reins import batches, bills, spend
from reins.store import connect, now, tx


def fake(rows_by_provider):
    def make(p):
        def f(s, lo, hi):
            v = rows_by_provider[p]
            if isinstance(v, Exception):
                raise v
            return [dict(r) for r in v]
        return f
    return {p: make(p) for p in rows_by_provider}


class Bills(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ("REINS_HOME", "REINS_SESSION")}
        self.tmp = Path(tempfile.mkdtemp(prefix="reins-bills-"))
        os.environ["REINS_HOME"] = str(self.tmp / "home")
        os.environ["REINS_SESSION"] = "owner"
        (self.tmp / "home").mkdir()
        (self.tmp / "home" / "config.toml").write_text(
            '[bills]\nproject = "infra"\nrunpod_key = "/x"\naws_profile = "p"\ncloudflare_token = "/y"\n')
        self.con = connect(self.tmp / "home")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def usd(self, provider, day=None):
        q = "SELECT COALESCE(SUM(amount),0) FROM spend_import WHERE provider=?" + (" AND day=?" if day else "")
        return round(self.con.execute(q, (provider, day) if day else (provider,)).fetchone()[0], 6)

    def test_second_pull_replaces(self):
        rows = {"aws": [{"day": "2026-11-29", "model": "usage", "purpose": "EC2", "amount": 1.0},
                        {"day": "2026-11-30", "model": "usage", "purpose": "EC2", "amount": 2.0}]}
        bills.pull(self.con, ["aws"], "2026-11-29", "2026-12-01", fetch=fake(rows))
        self.assertEqual(self.usd("aws"), 3.0)
        rows["aws"][1]["amount"] = 2.5                               # the provider settled 11-30 later
        r = bills.pull(self.con, ["aws"], "2026-11-29", "2026-12-01", fetch=fake(rows))
        self.assertEqual(self.usd("aws"), 3.5)
        self.assertEqual(self.usd("aws", "2026-11-30"), 2.5)
        self.assertEqual(r[0]["days"], 2)
        n = self.con.execute("SELECT COUNT(*) FROM spend_import_file WHERE source='pull:aws'").fetchone()[0]
        self.assertEqual(n, 2)                                       # one file per day, old ones gone

    def test_day_now_empty_is_cleared(self):
        rows = {"cloudflare": [{"day": "2026-11-22", "model": "invoice", "purpose": "invoice", "amount": 5.48}]}
        bills.pull(self.con, ["cloudflare"], "2026-11-22", "2026-11-23", fetch=fake(rows))
        rows["cloudflare"] = []
        bills.pull(self.con, ["cloudflare"], "2026-11-22", "2026-11-23", fetch=fake(rows))
        self.assertEqual(self.usd("cloudflare"), 0)
        self.assertIsNone(self.con.execute("SELECT 1 FROM spend_import_file WHERE source='pull:cloudflare'").fetchone())

    def test_hand_import_day_left_alone(self):
        f = self.tmp / "nov.csv"
        with f.open("w", newline="") as h:
            w = csv.DictWriter(h, fieldnames=list(spend.IMPORT_COLUMNS)); w.writeheader()
            w.writerow({"day": "2026-11-29", "provider": "runpod", "model": "pod", "purpose": "GPU pod a", "amount": "8",
                        "priced": "provider"})
        spend.import_history(self.con, f, "infra", "hand import")
        rows = {"runpod": [{"day": "2026-11-29", "model": "pod", "purpose": "GPU pod a", "amount": 8.0, "pod": "a"},
                           {"day": "2026-11-30", "model": "pod", "purpose": "GPU pod b", "amount": 1.0, "pod": "b"}]}
        r = bills.pull(self.con, ["runpod"], "2026-11-29", "2026-12-01", fetch=fake(rows))
        self.assertEqual(r[0]["skipped"], ["2026-11-29 (pod)"])
        self.assertEqual(self.usd("runpod"), 9.0)                    # not 17
        rows["runpod"].append({"day": "2026-11-29", "model": "network-volume", "purpose": "network volume v", "amount": 0.5})
        bills.pull(self.con, ["runpod"], "2026-11-29", "2026-12-01", fetch=fake(rows))
        self.assertEqual(self.usd("runpod"), 9.5)                    # that day's storage is still pulled

    def test_failure_isolated(self):
        rows = {"aws": RuntimeError("no network"),
                "cloudflare": [{"day": "2026-11-30", "model": "invoice", "purpose": "invoice", "amount": 5.0}]}
        r = {x["provider"]: x for x in bills.pull(self.con, ["aws", "cloudflare"], "2026-11-30", "2026-12-01", fetch=fake(rows))}
        self.assertIn("no network", r["aws"]["error"])
        self.assertEqual(self.usd("cloudflare"), 5.0)

    def test_pod_linked_to_batch(self):
        (self.tmp / "cases.txt").write_text("1\n")
        b = batches.open_(self.con, project="p", scope="braintree-wp5", type_="experiment", purpose="cloud run on pod abc123xyz",
                          case_file=self.tmp / "cases.txt", stages=[{"stage": "s", "module_version": None, "paid": 1,
                                                                     "spend_cap": None, "time_limit_s": None}])
        rows = {"runpod": [{"day": "2026-11-30", "model": "pod", "purpose": "GPU pod abc123xyz", "amount": 4.0, "pod": "abc123xyz"},
                           {"day": "2026-11-30", "model": "pod", "purpose": "GPU pod zzz", "amount": 1.0, "pod": "zzz"}]}
        bills.pull(self.con, ["runpod"], "2026-11-30", "2026-12-01", fetch=fake(rows))
        got = dict(self.con.execute("SELECT purpose, batch_label FROM spend_import").fetchall())
        self.assertEqual(got["GPU pod abc123xyz"], b)
        self.assertIsNone(got["GPU pod zzz"])

    def test_configured(self):
        self.assertEqual(bills.configured(), ["runpod", "aws", "cloudflare"])


    def test_default_window_includes_today(self):
        seen = {}
        def f(s, lo, hi):
            seen["lo"], seen["hi"] = lo, hi
            return []
        bills.pull(self.con, ["runpod"], fetch={"runpod": f})
        from datetime import datetime, timedelta, timezone
        today = datetime.now(timezone.utc).date()
        self.assertEqual(seen["hi"], today + timedelta(1))      # today so far is pulled (timer every 3 hours)
        self.assertEqual(seen["lo"], today - timedelta(3))      # plus the last [bills] days complete days

    def test_aws_cli_found_outside_path(self):
        home = self.tmp / "h"
        (home / ".local/bin").mkdir(parents=True)
        (home / ".local/bin/aws").write_text("")
        old = {k: os.environ.get(k) for k in ("HOME", "PATH")}
        os.environ["HOME"], os.environ["PATH"] = str(home), str(self.tmp / "nothing")
        try:
            self.assertEqual(bills.aws_cli({}), str(home / ".local/bin/aws"))
            self.assertEqual(bills.aws_cli({"aws_cli": "/opt/aws"}), "/opt/aws")
            (home / ".local/bin/aws").unlink()
            with self.assertRaises(Exception):
                bills.aws_cli({})
        finally:
            for k, v in old.items():
                os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
