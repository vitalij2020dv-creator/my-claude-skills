"""Тесты коннектора SEC EDGAR на фикстуре (без сети)."""

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arena import forecast as fc  # noqa: E402
from arena.data import CsvPriceSource  # noqa: E402
from arena.fundamentals import facts_from_companyfacts  # noqa: E402
from arena.journal import Journal  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
from test_arena import _next_weekday, _write_prices  # noqa: E402


def _entry(start, end, filed, val, form="10-Q"):
    return {"start": start, "end": end, "val": val, "filed": filed, "form": form,
            "fy": 2026, "fp": "Q"}


COMPANYFACTS = {"facts": {"us-gaap": {
    "Revenues": {"units": {"USD": [
        _entry("2025-06-01", "2025-08-31", "2025-09-10", 100.0),   # квартал годом раньше
        _entry("2026-06-01", "2026-08-31", "2026-09-10", 120.0),   # свежий квартал, +20%
        _entry("2026-09-01", "2026-11-30", "2026-12-15", 200.0),   # подан ПОЗЖЕ даты прогноза
    ]}},
    "Assets": {"units": {"USD": [
        {"end": "2026-08-31", "val": 500.0, "filed": "2026-09-10", "form": "10-Q"},
        {"end": "2026-11-30", "val": 999.0, "filed": "2026-12-15", "form": "10-Q"},
    ]}},
}}}


def test_facts_exclude_filings_after_as_of():
    facts = facts_from_companyfacts(COMPANYFACTS, date(2026, 10, 7))
    assert facts["revenue_quarter"]["value"] == 120.0
    assert facts["revenue_quarter"]["date"] == "2026-09-10"   # дата факта = дата подачи
    assert facts["assets"]["value"] == 500.0                   # 999 подан позже
    assert all(f["date"] <= "2026-10-07" for f in facts.values())


def test_facts_include_year_over_year_growth():
    facts = facts_from_companyfacts(COMPANYFACTS, date(2026, 10, 7))
    assert facts["revenue_quarter_yoy"]["value"] == 0.2


def test_later_as_of_sees_later_filing():
    facts = facts_from_companyfacts(COMPANYFACTS, date(2026, 12, 20))
    assert facts["revenue_quarter"]["value"] == 200.0


def test_no_data_before_any_filing():
    assert facts_from_companyfacts(COMPANYFACTS, date(2025, 1, 1)) == {}


class FakeProvider:
    def facts(self, ticker, as_of):
        return facts_from_companyfacts(COMPANYFACTS, as_of)


def test_fundamental_group_gets_data_in_forecast(tmp_path):
    folder = tmp_path / "prices"
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0)]:
        _write_prices(folder, ticker, date(2026, 1, 1), days=200, base=base)
    last = date.fromisoformat(
        (folder / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    target = _next_weekday(last)

    rec = fc.run_forecast("ABC", target, CsvPriceSource(folder), Journal(tmp_path / "d"),
                          dry_run=True, fundamentals=FakeProvider())
    assert rec["agents"]["fundamental"]["included"] is True
    assert "fundamental" not in rec["verdict"]["missing_groups"]
