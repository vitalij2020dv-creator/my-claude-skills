"""Данные агента «Макро»: сырьё, ставки, валюты.

1. Yahoo (через тот же источник котировок): ежедневная история фьючерсов на сырьё, доходность
   10-летних облигаций США, индекс доллара, USD/CAD. История честная: берём бары только до даты
   прогноза (Q15), поэтому работает и для прошлых дат.
2. Trading Economics, официальный API: текущий срез по товарам, которых нет на Yahoo
   (литий, сталь, руда, уголь и т.д.). Ключ — переменная ARENA_TE_KEY, без неё гостевой доступ.
   Срез — это «сейчас», поэтому товар попадает к агенту, только если дата среза не позже даты
   прогноза и не старше нескольких дней. Для прошлых дат срез автоматически не используется.
"""

import json
import os
import re
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

# тикер Yahoo -> (имя факта, подпись)
YAHOO_SERIES = {
    "CL=F": ("oil_wti", "нефть WTI"),
    "BZ=F": ("oil_brent", "нефть Brent"),
    "NG=F": ("natural_gas", "природный газ"),
    "GC=F": ("gold", "золото"),
    "SI=F": ("silver", "серебро"),
    "HG=F": ("copper", "медь"),
    "PL=F": ("platinum", "платина"),
    "ZW=F": ("wheat", "пшеница"),
    "ZC=F": ("corn", "кукуруза"),
    "PA=F": ("palladium", "палладий"),
    "ALI=F": ("aluminum", "алюминий"),
    "HO=F": ("heating_oil", "мазут / дизель"),
    "RB=F": ("gasoline", "бензин"),
    "ZS=F": ("soybeans", "соя"),
    "KC=F": ("coffee", "кофе"),
    "SB=F": ("sugar", "сахар"),
    "CC=F": ("cocoa", "какао"),
    "CT=F": ("cotton", "хлопок"),
    "LIT": ("lithium_etf", "литий (ETF Global X Lithium, косвенный ориентир)"),
    "URA": ("uranium_etf", "уран (ETF Global X Uranium, косвенный ориентир)"),
    "SLX": ("steel_etf", "сталь (ETF VanEck Steel, косвенный ориентир)"),
    "^TNX": ("us10y_yield", "доходность 10-летних облигаций США, %"),
    "DX-Y.NYB": ("dollar_index", "индекс доллара"),
    "CAD=X": ("usd_cad", "курс USD/CAD"),
}
# товары, которые уже есть из Yahoo: из среза TE их не дублируем
COVERED = re.compile(r"^(crude oil|wti|brent|natural gas|gold|silver|copper|platinum|wheat|corn)\b", re.I)
TE_URL = "https://api.tradingeconomics.com/markets/commodities?c={key}&f=json"
TE_NEWS_URL = "https://api.tradingeconomics.com/news?c={key}&f=json"
TE_NEWS_MAX = 6            # свежих экономических новостей
TE_NEWS_DAYS = 7           # не старше недели до даты прогноза
TE_MAX_ITEMS = 12          # самые заметные движения за неделю
TE_MAX_AGE_DAYS = 4        # срез старше этого относительно даты прогноза не берём


def _fact(value: float, day: date, label: str) -> dict:
    return {"value": round(value, 4), "date": day.isoformat(), "label": label}


def yahoo_macro_facts(source, start: date, as_of: date, report: dict) -> dict:
    facts = {}
    for ticker, (name, label) in YAHOO_SERIES.items():
        try:
            bars = source.bars(ticker, start, as_of)
        except Exception as exc:  # один ряд не загрузился — остальные берём
            report["errors"].append(f"{label}: {exc}")
            continue
        if not bars:
            continue
        closes, day = [b.close for b in bars], bars[-1].day
        facts[f"{name}_close"] = _fact(closes[-1], day, label + ", закрытие")
        if len(closes) >= 6:
            facts[f"{name}_return_5d"] = _fact(closes[-1] / closes[-6] - 1, day, label + ", изменение за 5 дней")
        if len(closes) >= 21:
            facts[f"{name}_return_20d"] = _fact(closes[-1] / closes[-21] - 1, day, label + ", изменение за 20 дней")
        report["yahoo_series"] += 1
    return facts


def _num(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # NaN -> None


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:30]


def te_facts(items: list, as_of: date, report: dict) -> dict:
    """Срез Trading Economics -> факты. Формат ответа разбирается терпимо к названиям полей."""
    rows = []
    for it in items if isinstance(items, list) else []:
        name = str(it.get("Name") or it.get("name") or "").strip()
        if not name or COVERED.match(name):
            continue
        raw_day = str(it.get("Date") or it.get("LastUpdate") or it.get("date") or "")
        try:
            day = datetime.fromisoformat(raw_day.replace("Z", "+00:00")[:19]).date()
        except ValueError:
            continue
        if day > as_of:
            report["te_skipped_future"] += 1
            continue
        if (as_of - day).days > TE_MAX_AGE_DAYS:
            report["te_skipped_stale"] += 1
            continue
        weekly = _num(it.get("WeeklyPercentualChange"))
        if weekly is None:
            continue
        rows.append((abs(weekly), name, day, weekly, it))
    facts = {}
    for _, name, day, weekly, it in sorted(rows, key=lambda r: -r[0])[:TE_MAX_ITEMS]:
        fact = {"value": round(weekly, 3), "date": day.isoformat(),
                "label": f"{name}: изменение за неделю, %"}
        for key, out in (("Last", "price"), ("DailyPercentualChange", "daily_pct"),
                         ("MonthlyPercentualChange", "monthly_pct"), ("YearlyPercentualChange", "yearly_pct")):
            if _num(it.get(key)) is not None:
                fact[out] = round(_num(it[key]), 3)
        if it.get("Unit"):
            fact["unit"] = str(it["Unit"])
        facts[f"te_{_slug(name)}_weekly_pct"] = fact
    return facts


def te_news_facts(items: list, as_of: date, report: dict) -> dict:
    """Лента новостей Trading Economics -> факты te_news_N (только до даты прогноза, не старше недели)."""
    rows = []
    for it in items if isinstance(items, list) else []:
        title = str(it.get("title") or "").strip()
        try:
            day = datetime.fromisoformat(str(it.get("date") or "").replace("Z", "+00:00")[:19]).date()
        except ValueError:
            continue
        if not title or day > as_of or (as_of - day).days > TE_NEWS_DAYS:
            continue
        rows.append((day, title, it))
    facts = {}
    for n, (day, title, it) in enumerate(sorted(rows, key=lambda r: r[0], reverse=True)[:TE_NEWS_MAX], start=1):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(it.get("description") or ""))).strip()
        facts[f"te_news_{n}"] = {"value": title, "date": day.isoformat(), "text": text[:600],
                                 "label": " · ".join(str(x) for x in (it.get("category"), it.get("country")) if x)}
    return facts


def _te_get(url_template: str, key: str | None) -> list:
    key = key or os.environ.get("ARENA_TE_KEY") or "guest:guest"
    request = urllib.request.Request(url_template.format(key=urllib.parse.quote(key, safe=":")),
                                     headers={"User-Agent": "ArenaResearch/0.1 (personal research tool)"})
    with urllib.request.urlopen(request, timeout=20) as resp:
        return json.loads(resp.read(3_000_000).decode("utf-8"))


def fetch_te(key: str | None = None) -> list:
    return _te_get(TE_URL, key)


def fetch_te_news(key: str | None = None) -> list:
    return _te_get(TE_NEWS_URL, key)


class MacroProvider:
    def __init__(self, use_te: bool | None = None, te_fetch=fetch_te, te_news_fetch=fetch_te_news):
        """Trading Economics — только с ключом ARENA_TE_KEY: гостевой доступ к API закрыт
        (HTTP 410 на живом запуске)."""
        self.use_te = bool(os.environ.get("ARENA_TE_KEY")) if use_te is None else use_te
        self.te_fetch = te_fetch
        self.te_news_fetch = te_news_fetch
        self.last_report: dict = {}

    def facts(self, as_of: date, source, start: date, cutoff: date | None = None) -> dict:
        """Ряды и срезы до границы знаний cutoff (день перед целевой датой)."""
        as_of = cutoff or as_of
        report = {"yahoo_series": 0, "te_status": "нужен ключ ARENA_TE_KEY", "te_items": 0, "te_skipped_future": 0,
                  "te_skipped_stale": 0, "te_news": 0, "errors": []}
        self.last_report = report
        facts = yahoo_macro_facts(source, start, as_of, report)
        if self.use_te:
            try:
                te = te_facts(self.te_fetch(), as_of, report)
                facts.update(te)
                report.update(te_status="ok", te_items=len(te))
            except Exception as exc:  # нет доступа, гостевой доступ не покрывает сырьё и т.п.
                report["te_status"] = "ошибка"
                report["errors"].append(f"Trading Economics: {exc}")
            try:
                news = te_news_facts(self.te_news_fetch(), as_of, report)
                facts.update(news)
                report["te_news"] = len(news)
            except Exception as exc:
                report["errors"].append(f"Trading Economics, новости: {exc}")
        if report["errors"]:
            print("Предупреждение: макро: " + "; ".join(report["errors"][:3]), file=sys.stderr)
        return facts
