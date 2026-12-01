"""Тесты платформы. Запуск: python -m pytest tests -q (из корня репозитория)."""

import csv
import math
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arena import forecast as fc  # noqa: E402
from arena import qc, stats  # noqa: E402
from arena.config import ACCURACY_THRESHOLD, AGENTS  # noqa: E402
from arena.data import CsvPriceSource  # noqa: E402
from arena.journal import Journal  # noqa: E402


def _write_prices(folder: Path, ticker: str, start: date, days: int, base: float) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"{ticker}.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["date", "open", "high", "low", "close", "volume"])
        day, n, price = start, 0, base
        while n < days:
            if day.weekday() < 5:
                price *= 1 + 0.01 * math.sin(n / 3)  # детерминированное колебание
                writer.writerow([day.isoformat(), price, price * 1.01, price * 0.99,
                                 price, 1_000_000 + n])
                n += 1
            day += timedelta(days=1)


def _next_weekday(day: date) -> date:
    day = day + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


@pytest.fixture()
def prices(tmp_path):
    """Котировки заканчиваются до TARGET: биржа по целевой дате ещё не прошла."""
    folder = tmp_path / "prices"
    start = date(2026, 1, 1)
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0)]:
        _write_prices(folder, ticker, start, days=200, base=base)
    return folder


@pytest.fixture()
def target(prices):
    """Целевая дата — первая сессия после последнего бара в данных."""
    last = date.fromisoformat(
        (prices / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    return _next_weekday(last)


@pytest.fixture()
def journal(tmp_path):
    return Journal(tmp_path / "data")


class SpySource(CsvPriceSource):
    """Запоминает, до какой даты запрашивались данные (проверка point-in-time)."""

    def __init__(self, directory):
        super().__init__(directory)
        self.requested_ends = []

    def bars(self, ticker, start, end):
        self.requested_ends.append(end)
        return super().bars(ticker, start, end)


def test_forecast_uses_only_data_before_target(prices, journal, target):
    source = SpySource(prices)
    rec = fc.run_forecast("ABC", target, source, journal, dry_run=True)
    assert date.fromisoformat(rec["as_of"]) < target
    assert all(end < target for end in source.requested_ends)
    assert rec["horizon"] == 1


def test_dry_run_without_news_data_is_incomplete_not_neutral(prices, journal, target):
    rec = fc.run_forecast("ABC", target, CsvPriceSource(prices), journal, dry_run=True)
    assert rec["verdict"]["complete"] is False
    assert rec["verdict"]["label"] == "неполный"
    assert rec["verdict"]["recommendation"] is None
    assert {"fundamental", "news", "macro"} <= set(rec["verdict"]["missing_groups"])
    assert rec["agents"]["trading"]["included"] is True   # объёмы считаются из котировок всегда
    assert rec["agents"]["technical"]["included"] is True


def test_weekend_target_is_rejected(prices, journal, target):
    saturday = target + timedelta(days=(5 - target.weekday()) % 7)
    with pytest.raises(ValueError):
        fc.run_forecast("ABC", saturday, CsvPriceSource(prices), journal, dry_run=True)


def test_corridor_is_symmetric_and_grows_with_horizon():
    low1, high1 = fc.corridor(100, 0.02, 1)
    low4, high4 = fc.corridor(100, 0.02, 4)
    assert low1 < 100 < high1
    assert (high4 - low4) > (high1 - low1)
    assert pytest.approx(100 - low1) == high1 - 100


def test_qc_flags_lookahead_and_fabricated_facts():
    as_of = date(2026, 11, 2)
    facts = {"close": {"value": 101.5, "date": "2026-11-02"}}
    raw = {"score": 0.5, "low": 99.0, "high": 101.0, "reasoning": "ok", "cited": [
        {"name": "close", "value": 101.5, "date": "2026-11-03"},  # будущее
        {"name": "news_x", "date": "2026-11-02"},                 # выдуман
    ]}
    codes = {v["code"]: v["severity"] for v in qc.check_output(raw, as_of, facts)}
    assert codes == {"lookahead": qc.CRITICAL, "fabricated": qc.CRITICAL}


def test_qc_minor_format_issue_does_not_exclude_agent():
    raw = {"score": 0.3, "low": 99.0, "high": 101.0, "reasoning": "", "cited": []}
    violations = qc.check_output(raw, date(2026, 11, 2), {}, close=100.0)
    assert violations and not qc.has_critical(violations)
    assert qc.is_included(raw, violations)


def test_qc_rejects_inverted_or_far_bounds():
    as_of = date(2026, 11, 2)
    inverted = {"score": 0.0, "low": 105.0, "high": 100.0, "reasoning": "x", "cited": []}
    far = {"score": 0.0, "low": 50.0, "high": 101.0, "reasoning": "x", "cited": []}
    assert not qc.is_included(inverted, qc.check_output(inverted, as_of, {}, close=100.0))
    assert not qc.is_included(far, qc.check_output(far, as_of, {}, close=100.0))
    ok = {"score": 0.0, "low": 99.0, "high": 101.0, "reasoning": "x", "cited": []}
    assert qc.is_included(ok, qc.check_output(ok, as_of, {}, close=100.0))


def test_assign_credit_goes_to_closest_bound_per_side():
    positions = {
        "news": {"low": 98.0, "high": 103.0},
        "sector": {"low": 99.5, "high": 104.0},
        "technical": {"low": 97.0, "high": 110.0},
    }
    credit = fc.assign_credit(positions, day_low=99.0, day_high=103.2)
    assert credit["low"] == ["sector"]   # 99.5 ближе к 99.0, чем 98.0 и 97.0
    assert credit["high"] == ["news"]    # 103.0 ближе к 103.2, чем 104.0 и 110.0
    assert fc.assign_credit({}, 1.0, 2.0) == {"low": [], "high": []}


def test_debate_round_runs_for_agents_with_data(prices, journal, target):
    rec = fc.run_forecast("ABC", target, CsvPriceSource(prices), journal, dry_run=True)
    assert rec["debate_rounds"] == 2
    for name in ("technical", "sector"):
        assert rec["agents"][name]["included"]
        assert "round1" in rec["agents"][name]
    single = fc.run_forecast("ABC", target, CsvPriceSource(prices), journal, dry_run=True,
                             debate=False)
    assert single["debate_rounds"] == 1


def test_debate_credit_counts_won_bounds():
    records = [{
        "target_date": f"2026-01-{i:02d}", "horizon": 1,
        "agents": {"news": {"included": True, "violations": []}},
        "outcome": {"hit_agent": {"news": True}, "hit_baseline": True,
                    "credit": {"low": ["news"], "high": []}},
    } for i in range(1, 21)]
    result = stats.debate_credit(records, "news")
    assert result["n"] == 20 and result["won"] == 20 and result["total"] == 40
    assert result["share"] == 0.5


def test_rating_passes_only_above_threshold_and_baseline():
    def rec(day, hit_agent, hit_base):
        return {
            "target_date": day, "horizon": 1,
            "agents": {"news": {"included": True, "violations": []}},
            "outcome": {"hit_agent": {"news": hit_agent}, "hit_baseline": hit_base},
        }

    good = [rec(f"2026-01-{i:02d}", i % 10 != 0, i % 2 == 0) for i in range(1, 29)]
    # 25 из 28 попаданий ≈ 89% против базы 50% — проходит
    result = stats.agent_rating(good, "news", 1)
    assert result["n"] == 28 and result["accuracy"] > ACCURACY_THRESHOLD
    assert result["status"] == "в норме"

    weak = [rec(f"2026-01-{i:02d}", i % 2 == 0, i % 2 == 0) for i in range(1, 29)]
    # 50% — ниже порога
    assert "НИЖЕ ПОРОГА" in stats.agent_rating(weak, "news", 1)["status"]


def test_rating_not_judged_on_small_sample():
    records = [{"target_date": "2026-01-01", "horizon": 1,
                "agents": {"news": {"included": True, "violations": []}},
                "outcome": {"hit_agent": {"news": False}, "hit_baseline": False}}]
    assert "мало данных" in stats.agent_rating(records, "news", 1)["status"]


def test_score_pending_fills_outcome_after_session(prices, journal, target):
    fc.run_forecast("ABC", target, CsvPriceSource(prices), journal, dry_run=True)
    # Биржа ещё не прошла: исхода нет
    assert fc.score_pending(journal, CsvPriceSource(prices), "ABC") == 0
    # Появилась фактическая сессия по целевой дате
    with (prices / "ABC.csv").open("a", newline="", encoding="utf-8") as fh:
        fh.write(f"{target.isoformat()},101,102,100,101.2,1000000\n")
    assert fc.score_pending(journal, CsvPriceSource(prices), "ABC") == 1
    saved = journal.get("ABC", target)
    assert saved["outcome"]["close"] == 101.2
    # Агенты с данными (технический и сектор по индексам) попадают в исходы; без данных — нет
    assert set(saved["outcome"]["hit_agent"]) == {"technical", "sector", "trading"}
    assert set(AGENTS) >= set(saved["outcome"]["hit_agent"])
