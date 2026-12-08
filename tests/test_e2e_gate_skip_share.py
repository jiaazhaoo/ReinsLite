"""e2e gate_input_pool1.py: REINS_GATE_SKIP=pool_share skips the pool-share check and records it (user 2026-12-08)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "adapters" / "e2e" / "gate_input_pool1.py"


def _load():
    s = importlib.util.spec_from_file_location("gate_input_pool1", GATE)
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    m.units = lambda: (0, 5, "5 passed")
    return m


def test_skip_tier_pool_share(tmp_path, monkeypatch):
    m = _load()
    m.share = lambda: pytest.fail("pool-share check ran although skipped")
    monkeypatch.setenv("REINS_GATE_SKIP", "pool_share")
    out = tmp_path / "g.json"
    monkeypatch.setattr(sys, "argv", ["gate", "--out", str(out)])
    assert m.main() == 0
    assert "skip-tier pool_share" in json.loads(out.read_text())["skipped"]


def test_other_skip_still_runs_share(tmp_path, monkeypatch):
    m = _load()
    ran = []
    m.share = lambda: (ran.append(1), (0, "x 0"))[1]
    monkeypatch.setenv("REINS_GATE_SKIP", "upstream")
    monkeypatch.setattr(sys, "argv", ["gate", "--out", str(tmp_path / "g.json")])
    assert m.main() == 0 and ran
