"""Журнал прогнозов: один JSON-файл на тикер и целевую дату (Q17).

Структура: arena_data/journal/{TICKER}/{YYYY-MM-DD}.json
"""

import json
from datetime import date
from pathlib import Path

from .config import DATA_DIR


class Journal:
    def __init__(self, base: Path = DATA_DIR):
        self.base = Path(base)

    def _path(self, ticker: str, target: date) -> Path:
        return self.base / "journal" / ticker.upper() / f"{target.isoformat()}.json"

    def get(self, ticker: str, target: date) -> dict | None:
        path = self._path(ticker, target)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def save(self, record: dict) -> Path:
        path = self._path(record["ticker"], date.fromisoformat(record["target_date"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)  # атомарная замена, чтобы не сломать файл при сбое
        return path

    def records(self, ticker: str | None = None) -> list[dict]:
        root = self.base / "journal"
        if not root.exists():
            return []
        folders = [root / ticker.upper()] if ticker else sorted(root.iterdir())
        out = []
        for folder in folders:
            if folder.is_dir():
                for path in sorted(folder.glob("*.json")):
                    out.append(json.loads(path.read_text(encoding="utf-8")))
        return sorted(out, key=lambda r: (r["ticker"], r["target_date"]))
