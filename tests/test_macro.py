"""Тесты агента «Макро»: ряды Yahoo и срез Trading Economics (без сети)."""

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from arena import forecast as fc  # noqa: E402
from arena import macro  # noqa: E402
from arena.data import CsvPriceSource  # noqa: E402
from arena.journal import Journal  # noqa: E402
from test_arena import _next_weekday, _write_prices  # noqa: E402

TE_ITEMS = [
    {"Name": "Lithium", "Date": "2026-10-07T00:00:00", "Last": 92000, "Unit": "CNY/T",
     "DailyPercentualChange": 1.2, "WeeklyPercentualChange": 6.5, "MonthlyPercentualChange": 12.0},
    {"Name": "Steel", "Date": "2026-10-06T00:00:00", "Last": 3100, "WeeklyPercentualChange": -2.1},
    {"Name": "Crude Oil", "Date": "2026-10-07T00:00:00", "Last": 70, "WeeklyPercentualChange": 3.0},   # есть в Yahoo
    {"Name": "Coal", "Date": "2026-10-09T00:00:00", "Last": 110, "WeeklyPercentualChange": 9.0},      # новее даты
    {"Name": "Cocoa", "Date": "2026-09-01T00:00:00", "Last": 8000, "WeeklyPercentualChange": 4.0},    # устарел
    {"Name": "Nickel", "Date": "2026-10-07T00:00:00", "Last": 16000, "WeeklyPercentualChange": None},
]
TE_NEWS = [
    {"title": "Oil prices rise on supply worries", "date": "2026-10-06T14:00:00", "description": "<p>Brent up.</p>",
     "category": "Crude Oil", "country": "Commodity"},
    {"title": "Future headline", "date": "2026-10-09T10:00:00"},
    {"title": "Old headline", "date": "2026-09-01T10:00:00"},
]


def _report():
    return {"yahoo_series": 0, "te_skipped_future": 0, "te_skipped_stale": 0, "errors": []}


def test_te_snapshot_only_up_to_forecast_date():
    report = _report()
    facts = macro.te_facts(TE_ITEMS, date(2026, 10, 7), report)
    assert list(facts) == ["te_lithium_weekly_pct", "te_steel_weekly_pct"]   # по силе движения
    assert facts["te_lithium_weekly_pct"]["value"] == 6.5 and facts["te_lithium_weekly_pct"]["price"] == 92000
    assert report["te_skipped_future"] == 1 and report["te_skipped_stale"] == 1


def test_te_news_filtered_by_date():
    facts = macro.te_news_facts(TE_NEWS, date(2026, 10, 7), _report())
    assert [f["value"] for f in facts.values()] == ["Oil prices rise on supply worries"]
    assert facts["te_news_1"]["text"] == "Brent up." and facts["te_news_1"]["label"] == "Crude Oil · Commodity"


def _setup(tmp_path):
    folder = tmp_path / "prices"
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0),
                         ("CL=F", 70.0), ("GC=F", 2400.0), ("^TNX", 4.2), ("CAD=X", 1.37)]:
        _write_prices(folder, ticker, date(2026, 1, 1), days=200, base=base)
    last = date.fromisoformat(
        (folder / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    return CsvPriceSource(folder), _next_weekday(last), last


def test_yahoo_series_facts_are_dated_before_forecast(tmp_path):
    source, target, last = _setup(tmp_path)
    provider = macro.MacroProvider(use_te=False)
    facts = provider.facts(last, source, date(2025, 10, 1))
    assert {"oil_wti_close", "oil_wti_return_20d", "gold_return_5d", "us10y_yield_close", "usd_cad_close"} <= set(facts)
    assert all(f["date"] <= last.isoformat() for f in facts.values())
    assert provider.last_report["yahoo_series"] == 4


def test_macro_agent_takes_part_and_te_failure_is_reported(tmp_path):
    source, target, last = _setup(tmp_path)

    def broken():
        raise OSError("403 guest access")

    provider = macro.MacroProvider(use_te=True, te_fetch=broken, te_news_fetch=lambda: TE_NEWS)
    rec = fc.run_forecast("ABC", target, source, Journal(tmp_path / "d"), dry_run=True, macro=provider)
    assert rec["agents"]["macro"]["included"] is True
    assert rec["macro_source"]["te_status"] == "ошибка" and rec["macro_source"]["yahoo_series"] == 4



def test_te_not_called_without_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ARENA_TE_KEY", raising=False)
    source, target, last = _setup(tmp_path)

    def must_not_call():
        raise AssertionError("TE вызван без ключа")

    provider = macro.MacroProvider(te_fetch=must_not_call, te_news_fetch=must_not_call)
    facts = provider.facts(last, source, date(2025, 10, 1))
    assert provider.last_report["te_status"].startswith("нужен ключ") and facts
