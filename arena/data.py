"""Источники котировок.

Главное правило (Q15): источник отдаёт бары только в заданном диапазоне дат,
поэтому вызывающий код сам решает, до какой даты смотреть. Прогноз на дату T
запрашивает данные только до T-1.
"""

import csv
import math
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


@dataclass(frozen=True)
class Bar:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float


def _finite(*values: float) -> bool:
    return all(math.isfinite(v) for v in values)


class PriceSource:
    def bars(self, ticker: str, start: date, end: date) -> list[Bar]:
        """Дневные бары в диапазоне [start, end] включительно, по возрастанию даты."""
        raise NotImplementedError


class CsvPriceSource(PriceSource):
    """Котировки из файлов {directory}/{TICKER}.csv с колонками
    date,open,high,low,close,volume. Удобно для тестов и офлайн-работы."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def bars(self, ticker, start, end):
        path = self.directory / f"{ticker.upper()}.csv"
        if not path.exists():
            return []
        out = []
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                day = date.fromisoformat(row["date"])
                if start <= day <= end:
                    values = [float(row[k]) for k in ("open", "high", "low", "close", "volume")]
                    if _finite(*values):  # пустые значения пропускаем
                        out.append(Bar(day, *values))
        return sorted(out, key=lambda b: b.day)


class YahooPriceSource(PriceSource):
    """Дневные котировки через yfinance (бесплатно, Q2). Для Канады — тикеры с .TO."""

    def bars(self, ticker, start, end):
        import yfinance as yf  # импорт здесь, чтобы тесты не требовали сети

        frame = yf.Ticker(ticker).history(
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),
            auto_adjust=False,
        )
        return bars_from_frame(frame, ticker)


def bars_from_frame(frame, ticker: str = "") -> list[Bar]:
    """Бары из таблицы yfinance. Строки с пустыми значениями (например, день, торги которого
    ещё не закрыты) пропускаются, иначе NaN портит все расчёты."""
    out, skipped = [], 0
    for index, row in frame.iterrows():
        values = [float(row[k]) for k in ("Open", "High", "Low", "Close", "Volume")]
        if _finite(*values):
            out.append(Bar(index.date(), *values))
        else:
            skipped += 1
    if skipped:
        print(f"Предупреждение: {ticker or 'тикер'}: пропущено баров с пустыми значениями: {skipped}",
              file=sys.stderr)
    return out


def make_source(spec: str) -> PriceSource:
    """spec: 'yahoo' или 'csv:/путь/к/папке'."""
    if spec == "yahoo":
        return YahooPriceSource()
    if spec.startswith("csv:"):
        return CsvPriceSource(Path(spec[4:]))
    raise ValueError(f"Неизвестный источник котировок: {spec}")
