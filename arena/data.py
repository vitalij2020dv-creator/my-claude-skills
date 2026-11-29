"""Источники котировок.

Главное правило (Q15): источник отдаёт бары только в заданном диапазоне дат,
поэтому вызывающий код сам решает, до какой даты смотреть. Прогноз на дату T
запрашивает данные только до T-1.
"""

import csv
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
                    out.append(Bar(day, float(row["open"]), float(row["high"]),
                                   float(row["low"]), float(row["close"]),
                                   float(row["volume"])))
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
        out = []
        for index, row in frame.iterrows():
            out.append(Bar(index.date(), float(row["Open"]), float(row["High"]),
                           float(row["Low"]), float(row["Close"]), float(row["Volume"])))
        return out


def make_source(spec: str) -> PriceSource:
    """spec: 'yahoo' или 'csv:/путь/к/папке'."""
    if spec == "yahoo":
        return YahooPriceSource()
    if spec.startswith("csv:"):
        return CsvPriceSource(Path(spec[4:]))
    raise ValueError(f"Неизвестный источник котировок: {spec}")
