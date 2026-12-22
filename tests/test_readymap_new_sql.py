"""The ReadyMap gate runs every new SQL file of a branch, one renamed inside it included (2026-12-22)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "adapters" / "readymap" / "new_sql.sh"


class NewSql(unittest.TestCase):
    def test_renamed_removed_and_undo(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "qa" / "deploy"
            d.mkdir(parents=True)

            def git(*a):
                return subprocess.run(["git", "-C", t, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                                      capture_output=True, text=True).stdout

            def commit():
                git("add", "-A")
                git("commit", "-qm", "x")

            git("init", "-q", "-b", "main")
            (d / "old_20260101.sql").write_text("SELECT 0;\n")
            commit()
            git("checkout", "-qb", "feat")
            for n in ("table_20260102", "switch", "gone_20260102", "switch_undo"):
                (d / f"{n}.sql").write_text("".join(f"SELECT '{n}', {i};\n" for i in range(30)))
            commit()
            git("mv", "qa/deploy/switch.sql", "qa/deploy/switch_20260102.sql")
            git("rm", "-q", "qa/deploy/gone_20260102.sql")
            commit()
            out = subprocess.run(["bash", str(TOOL), t, "main..HEAD"], check=True, capture_output=True, text=True).stdout.split()
            self.assertEqual(out, ["qa/deploy/table_20260102.sql", "qa/deploy/switch_20260102.sql"])
            none = subprocess.run(["bash", str(TOOL), t, "HEAD..HEAD"], check=True, capture_output=True, text=True).stdout
            self.assertEqual(none, "")

    def test_no_other_listing(self):
        for n in ("gate.sh", "swap_gate.sh"):
            self.assertNotIn("diff-filter=A", (TOOL.parent / n).read_text(), n)


if __name__ == "__main__":
    unittest.main()
