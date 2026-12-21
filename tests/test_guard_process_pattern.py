"""The Bash guard refuses pgrep/pkill -f with a pattern not anchored to a program (2026-12-21, after five incidents)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import guard  # noqa: E402


class ProcessPattern(unittest.TestCase):
    REFUSED = [
        'kill -STOP $(pgrep -f "reins dev finish")',
        'while pgrep -f "reins dev finish" >/dev/null; do sleep 30; done',
        'for p in `pgrep -f abc`; do kill $p; done',
        'pgrep -af "du -xsh"',
        'pkill -u me -f myjob',
        'pgrep -f -u me x',
        'until ! pgrep --full "automap_run b1"; do sleep 5; done',
    ]
    ALLOWED = [
        'pgrep -f "^python3 -m reins dev finish"',
        'pgrep -fx "^a b"',
        'pgrep postgres',
        'pkill -u me myjob',
        'echo "pkill -f foo"',
        'cat > note.md <<EOF\npgrep -f x\nEOF',
        'kill 1234',
    ]

    def test_refused(self):
        for c in self.REFUSED:
            self.assertIsNotNone(guard.unanchored_process_pattern(c), c)
            self.assertIsNotNone(guard.check_bash(c), c)

    def test_allowed(self):
        for c in self.ALLOWED:
            self.assertIsNone(guard.unanchored_process_pattern(c), c)


if __name__ == "__main__":
    unittest.main()
