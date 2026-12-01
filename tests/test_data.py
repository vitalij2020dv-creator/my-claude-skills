"""Тесты чтения котировок: пустые значения не должны портить расчёты."""

import csv
import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from arena import forecast as fc  # noqa: E402
from arena.data import CsvPriceSource, bars_from_frame  # noqa: E402
from arena.journal import Journal  # noqa: E402
from test_arena import _next_weekday, _write_prices  # noqa: E402


def test_yahoo_frame_skips_rows_with_nan(capsys):
    index = pd.to_datetime(["2026-11-27", "2026-11-30", "2026-12-01"])
    frame = pd.DataFrame({
        "Open": [10.0, 11.0, float("nan")], "High": [11.0, 12.0, float("nan")],
        "Low": [9.0, 10.0, float("nan")], "Close": [10.5, 11.5, float("nan")],
        "Volume": [100.0, 200.0, float("nan")],
    }, index=index)
    bars = bars_from_frame(frame, "ORCL")
    assert [b.day for b in bars] == [date(2026, 11, 27), date(2026, 11, 30)]
    assert "пропущено баров" in capsys.readouterr().err


def test_forecast_survives_nan_row_at_the_end(tmp_path):
    folder = tmp_path / "prices"
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0)]:
        _write_prices(folder, ticker, date(2026, 1, 1), days=200, base=base)
    last = date.fromisoformat(
        (folder / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    target = _next_weekday(_next_weekday(last))   # между ними — день с пустой строкой
    with (folder / "ABC.csv").open("a", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerow([_next_weekday(last).isoformat(), "nan", "nan", "nan", "nan", "nan"])

    rec = fc.run_forecast("ABC", target, CsvPriceSource(folder), Journal(tmp_path / "d"),
                          dry_run=True)
    assert rec["as_of"] == last.isoformat()
    assert rec["baseline"]["low"] == rec["baseline"]["low"]   # не NaN
    assert rec["agents"]["technical"]["included"] is True


def test_unfinished_session_bar_is_dropped_until_close():
    from datetime import datetime, timezone
    from arena.data import Bar, drop_unfinished
    bars = [Bar(date(2026, 11, 27), 1, 1, 1, 107.13, 1), Bar(date(2026, 11, 30), 1, 1, 1, 104.0, 1)]
    during = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)      # 12:00 по Нью-Йорку, торги идут
    after = datetime(2026, 11, 30, 21, 30, tzinfo=timezone.utc)      # 16:30 по Нью-Йорку, торги закрыты
    assert [b.day for b in drop_unfinished(bars, during)] == [date(2026, 11, 27)]
    assert len(drop_unfinished(bars, after)) == 2
    next_day = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    assert len(drop_unfinished(bars, next_day)) == 2                 # вчерашний бар закрыт
