"""Тесты записи спора: первый раунд сохраняется, нарушения второго раунда не теряются."""

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from arena import forecast as fc  # noqa: E402
from arena import stats  # noqa: E402
from arena.data import CsvPriceSource  # noqa: E402
from arena.journal import Journal  # noqa: E402
from test_arena import _next_weekday, _write_prices  # noqa: E402


def _setup(tmp_path):
    folder = tmp_path / "prices"
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0)]:
        _write_prices(folder, ticker, date(2026, 1, 1), days=200, base=base)
    last = date.fromisoformat(
        (folder / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    return CsvPriceSource(folder), Journal(tmp_path / "d"), _next_weekday(last)


def test_round1_snapshot_keeps_reasoning(tmp_path):
    source, journal, target = _setup(tmp_path)
    rec = fc.run_forecast("ABC", target, source, journal, dry_run=True)
    r1 = rec["agents"]["technical"]["round1"]
    assert r1["reasoning"] and "violations" in r1 and r1["included"] is True
    assert rec["agents"]["technical"]["debated"] is True


def test_critical_violation_in_round2_blocks_verdict(tmp_path, monkeypatch):
    source, journal, target = _setup(tmp_path)
    real = fc.run_agent_once

    def fake(agent, ticker, as_of, horizon, facts, history, client, dry_run,
             feedback=None, debate=None, reference=None):
        out = real(agent, ticker, as_of, horizon, facts, history, client, dry_run,
                   feedback, debate, reference)
        if debate is not None and agent.name == "technical":   # выдуманный факт в споре
            out["cited"] = [{"name": "ghost_news", "date": as_of.isoformat()}]
            out["reasoning"] = "Сошлюсь на новость, которой нет."
        return out

    monkeypatch.setattr(fc, "run_agent_once", fake)
    rec = fc.run_forecast("ABC", target, source, journal, dry_run=True)
    tech = rec["agents"]["technical"]
    assert tech["debate_failed"] is True
    assert tech["round2_rejected"]["reasoning"] == "Сошлюсь на новость, которой нет."
    assert any(v["code"] == "fabricated" for v in tech["round2_rejected"]["violations"])
    assert rec["verdict"]["blocked"] is True
    assert rec["verdict"]["label"] == "заблокирован ОТК"


def test_all_violations_counts_both_rounds_once():
    minor = {"code": "format", "severity": "minor", "detail": "x"}
    no_debate = {"violations": [minor], "round1": {"violations": [minor]}}
    assert len(stats.all_violations(no_debate)) == 1
    debated = {"violations": [minor], "debated": True, "round1": {"violations": [minor, minor]}}
    assert len(stats.all_violations(debated)) == 3
    rejected = {"violations": [minor], "debated": True, "debate_failed": True,
                "round1": {"violations": [minor]},
                "round2_rejected": {"violations": [minor, minor]}}
    assert len(stats.all_violations(rejected)) == 3
