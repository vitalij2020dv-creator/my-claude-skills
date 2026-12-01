"""Фундаментальные данные из SEC EDGAR (бесплатно, Q2). Только компании США.
Канадские эмитенты (SEDAR+) подключаются отдельным коннектором.

Правило point-in-time (Q15): факт доступен только после даты его подачи (`filed`).
Дата факта в контексте агента равна дате подачи, поэтому ОТК ловит ссылки на будущее.
"""

import json
import os
import urllib.request
from datetime import date, datetime
from pathlib import Path

from .config import DATA_DIR

# имя факта -> (допустимые теги us-gaap, единица, тип)
CONCEPTS = {
    "revenue": (["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                 "SalesRevenueNet"], "USD", "flow"),
    "net_income": (["NetIncomeLoss"], "USD", "flow"),
    "eps_diluted": (["EarningsPerShareDiluted"], "USD/shares", "flow"),
    "operating_cash_flow": (["NetCashProvidedByUsedInOperatingActivities"], "USD", "flow"),
    "assets": (["Assets"], "USD", "instant"),
    "liabilities": (["Liabilities"], "USD", "instant"),
}
QUARTER_DAYS = (80, 100)
YEAR_DAYS = (350, 380)


def _entries(data: dict, tags: list[str], unit: str) -> list[dict]:
    gaap = data.get("facts", {}).get("us-gaap", {})
    out = []
    for tag in tags:
        out += gaap.get(tag, {}).get("units", {}).get(unit, [])
    return [e for e in out if str(e.get("form", "")).startswith("10-")]


def _days(entry: dict) -> int | None:
    if "start" not in entry:
        return None
    return (date.fromisoformat(entry["end"]) - date.fromisoformat(entry["start"])).days


def _latest(entries: list[dict], as_of: date, span: tuple[int, int] | None) -> dict | None:
    """Самая свежая запись, поданная не позже as_of. Среди записей за один период — последняя поданная."""
    candidates = []
    for e in entries:
        if date.fromisoformat(e["filed"]) > as_of:
            continue
        if span is not None:
            days = _days(e)
            if days is None or not span[0] <= days <= span[1]:
                continue
        candidates.append(e)
    return max(candidates, key=lambda e: (e["end"], e["filed"]), default=None)


def _prior_year(entries: list[dict], current: dict, as_of: date) -> dict | None:
    """Тот же квартал годом раньше (конец периода ±20 дней), поданный не позже as_of."""
    target = date.fromisoformat(current["end"]).replace(year=date.fromisoformat(current["end"]).year - 1)
    best = None
    for e in entries:
        if date.fromisoformat(e["filed"]) > as_of:
            continue
        days = _days(e)
        if days is None or not QUARTER_DAYS[0] <= days <= QUARTER_DAYS[1]:
            continue
        if abs((date.fromisoformat(e["end"]) - target).days) <= 20:
            if best is None or e["filed"] > best["filed"]:
                best = e
    return best


def _fact(entry: dict) -> dict:
    return {"value": entry["val"], "date": entry["filed"], "period_end": entry["end"]}


def facts_from_companyfacts(data: dict, as_of: date) -> dict:
    """Факты для агента из ответа SEC companyfacts, только поданные не позже as_of."""
    out = {}
    for name, (tags, unit, kind) in CONCEPTS.items():
        entries = _entries(data, tags, unit)
        if kind == "instant":
            latest = _latest(entries, as_of, None)
            if latest:
                out[name] = _fact(latest)
            continue
        quarter = _latest(entries, as_of, QUARTER_DAYS)
        year = _latest(entries, as_of, YEAR_DAYS)
        if quarter:
            out[f"{name}_quarter"] = _fact(quarter)
        if year:
            out[f"{name}_year"] = _fact(year)
        if quarter and name in ("revenue", "net_income"):
            prior = _prior_year(entries, quarter, as_of)
            if prior and prior["val"] and prior["val"] > 0:
                out[f"{name}_quarter_yoy"] = {
                    "value": round(quarter["val"] / prior["val"] - 1, 4),
                    "date": quarter["filed"], "period_end": quarter["end"]}
    return out


class EdgarClient:
    """Загрузка данных SEC. SEC требует в User-Agent контакт заявителя: задайте его сами
    через ARENA_SEC_USER_AGENT (например, 'Название программы контакт@пример.com')."""

    def __init__(self, user_agent: str | None = None, cache_dir: Path | None = None):
        self.user_agent = user_agent or os.environ.get("ARENA_SEC_USER_AGENT")
        if not self.user_agent:
            raise RuntimeError("SEC требует контакт в User-Agent: задайте переменную "
                               "ARENA_SEC_USER_AGENT (формат: 'Название контакт')")
        self.cache_dir = Path(cache_dir) if cache_dir else DATA_DIR / "cache" / "sec"

    def _get_json(self, url: str, cache_name: str) -> dict:
        path = self.cache_dir / f"{cache_name}-{datetime.now():%Y%m%d}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return data

    def cik(self, ticker: str) -> str:
        table = self._get_json("https://www.sec.gov/files/company_tickers.json", "tickers")
        for row in table.values():
            if row["ticker"].upper() == ticker.upper():
                return f"{int(row['cik_str']):010d}"
        raise ValueError(f"{ticker} не найден в SEC (только компании США)")

    def submissions(self, ticker: str) -> dict:
        """Список подач компании в SEC (формы, даты, пункты 8-K)."""
        cik = self.cik(ticker)
        return self._get_json(f"https://data.sec.gov/submissions/CIK{cik}.json", f"submissions-{cik}")

    def facts(self, ticker: str, as_of: date) -> dict:
        cik = self.cik(ticker)
        data = self._get_json(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", f"facts-{cik}")
        return facts_from_companyfacts(data, as_of)
