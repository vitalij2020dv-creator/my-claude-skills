"""Данные агента «Торговля».

1. Объёмы из дневных баров (indicators.volume_facts) — всегда, без внешних сайтов.
2. FINRA: ежедневные файлы коротких продаж (Reg SHO, бесплатно, публично). Только бумаги США.
   Берём последние торговые дни не позже даты прогноза.
3. Yahoo через yfinance:
   - опционы (соотношение пут/колл, подразумеваемая волатильность) — это срез «сейчас»,
     поэтому используется, только если дата прогноза — сегодняшняя сессия (иначе заглядывание
     в будущее, Q15);
   - сделки инсайдеров с датами — только до даты прогноза, за 90 дней.
Каждая часть работает независимо: сбой одной не мешает остальным; итог — в last_report.
"""

import math
import sys
from datetime import date, datetime, timedelta

from .indicators import volume_facts

FINRA_URL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{day}.txt"
FINRA_DAYS = 5
INSIDER_DAYS = 90
LABELS = {"volume": "объёмы (из котировок)", "finra": "FINRA: короткие продажи",
          "short_interest": "короткие позиции (Yahoo)",
          "options": "опционы (Yahoo)", "insiders": "сделки инсайдеров (Yahoo)"}


def _fact(value, day: date, label: str) -> dict:
    return {"value": round(value, 4) if isinstance(value, float) else value,
            "date": day.isoformat(), "label": label}


def is_us(ticker: str) -> bool:
    return "." not in ticker and not ticker.startswith("^")


def yahoo_ticker(ticker: str):
    import yfinance as yf
    return yf.Ticker(ticker)


def records(frame) -> list[dict]:
    """DataFrame yfinance -> список словарей (индекс становится колонкой)."""
    if frame is None:
        return []
    if isinstance(frame, list):
        return frame
    if getattr(frame, "empty", True):
        return []
    return frame.reset_index().to_dict("records")


def to_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "date") and callable(value.date):   # pandas.Timestamp
        try:
            return value.date()
        except (TypeError, ValueError):
            return None
    try:
        return datetime.fromisoformat(str(value)[:19]).date()
    except ValueError:
        return None


def number(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


# ---------- FINRA ----------

def parse_finra(text: str, symbol: str) -> tuple[float, float] | None:
    """Строка файла FINRA: Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market."""
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) >= 5 and parts[1].upper() == symbol.upper():
            short, total = number(parts[2]), number(parts[4])
            if short is not None and total:
                return short, total
    return None


def finra_facts(fetch, symbol: str, as_of: date, report_errors: list) -> dict:
    ratios, day, tries, loaded, first_error = [], as_of, 0, 0, None
    while len(ratios) < FINRA_DAYS and tries < FINRA_DAYS + 5:
        if day.weekday() < 5:
            tries += 1
            try:
                found = parse_finra(fetch(FINRA_URL.format(day=day.strftime("%Y%m%d"))), symbol)
                loaded += 1
            except (OSError, RuntimeError, ValueError) as exc:   # праздник, файла нет, сеть
                found = None
                first_error = first_error or exc
            if found:
                ratios.append((day, found[0] / found[1]))
        day -= timedelta(days=1)
    if not loaded:   # ни один файл не загрузился — это ошибка источника, а не «нет данных»
        raise OSError(f"файлы FINRA не загрузились: {first_error}")
    if not ratios:
        return {}
    last_day, last = ratios[0]
    facts = {"short_volume_ratio": _fact(last, last_day, "доля коротких продаж в объёме дня (FINRA)")}
    if len(ratios) >= 3:
        avg = sum(r for _, r in ratios) / len(ratios)
        facts["short_volume_ratio_avg"] = _fact(avg, last_day,
                                                f"средняя доля коротких продаж за {len(ratios)} дн. (FINRA)")
    return facts


# ---------- опционы ----------

def options_facts(tk, close: float, as_of: date) -> dict:
    expirations = list(getattr(tk, "options", []) or [])[:2]
    put_vol = call_vol = put_oi = call_oi = 0.0
    ivs = []
    for exp in expirations:
        chain = tk.option_chain(exp)
        calls, puts = records(chain.calls), records(chain.puts)
        call_vol += sum(number(r.get("volume")) or 0 for r in calls)
        put_vol += sum(number(r.get("volume")) or 0 for r in puts)
        call_oi += sum(number(r.get("openInterest")) or 0 for r in calls)
        put_oi += sum(number(r.get("openInterest")) or 0 for r in puts)
        for side in (calls, puts):
            near = [r for r in side if number(r.get("strike")) and number(r.get("impliedVolatility"))]
            if near:
                atm = min(near, key=lambda r: abs(number(r["strike"]) - close))
                ivs.append(number(atm["impliedVolatility"]))
    facts = {}
    if call_vol:
        facts["put_call_volume"] = _fact(put_vol / call_vol, as_of,
                                         "соотношение пут/колл по объёму опционов (>1 больше ставок на падение)")
    if call_oi:
        facts["put_call_open_interest"] = _fact(put_oi / call_oi, as_of,
                                                "соотношение пут/колл по открытому интересу")
    if ivs:
        facts["implied_volatility_atm"] = _fact(sum(ivs) / len(ivs), as_of,
                                                "подразумеваемая годовая волатильность опционов около текущей цены")
    return facts


# ---------- инсайдеры ----------

def insider_facts(tk, as_of: date) -> dict:
    oldest = as_of - timedelta(days=INSIDER_DAYS)
    buys = sells = 0
    net_shares = 0.0
    last_day = None
    for r in records(getattr(tk, "insider_transactions", None)):
        day = to_date(r.get("Start Date") or r.get("startDate") or r.get("Date"))
        if day is None or not oldest <= day <= as_of:
            continue
        text = f"{r.get('Text') or ''} {r.get('Transaction') or ''}".lower()
        shares = number(r.get("Shares")) or 0
        if "sale" in text or "sell" in text:
            sells += 1
            net_shares -= shares
        elif "purchase" in text or "buy" in text:
            buys += 1
            net_shares += shares
        else:
            continue
        last_day = max(last_day, day) if last_day else day
    if last_day is None:
        return {}
    return {
        "insider_buys_90d": _fact(buys, last_day, "покупок акций инсайдерами за 90 дней"),
        "insider_sells_90d": _fact(sells, last_day, "продаж акций инсайдерами за 90 дней"),
        "insider_net_shares_90d": _fact(net_shares, last_day, "чистое изменение акций у инсайдеров за 90 дней"),
    }


def short_interest_facts(tk, cutoff: date) -> dict:
    """Короткие позиции из Yahoo (данные биржевого отчёта раз в две недели) с датой отчёта.
    Без даты отчёта факты не берём: нельзя доказать, что они были известны до прогноза."""
    info = getattr(tk, "info", None) or {}
    stamp = info.get("dateShortInterest")
    if not isinstance(stamp, (int, float)):
        return {}
    day = datetime.fromtimestamp(stamp).date()
    if day > cutoff:
        return {}
    facts = {}
    if number(info.get("shortPercentOfFloat")) is not None:
        facts["short_percent_float"] = _fact(number(info["shortPercentOfFloat"]), day,
                                             "доля акций в коротких позициях от свободного обращения")
    if number(info.get("shortRatio")) is not None:
        facts["short_ratio_days"] = _fact(number(info["shortRatio"]), day,
                                          "дней на покрытие коротких позиций при среднем объёме")
    now, prior = number(info.get("sharesShort")), number(info.get("sharesShortPriorMonth"))
    if now and prior:
        facts["short_interest_change_month"] = _fact(now / prior - 1, day,
                                                     "изменение коротких позиций за месяц")
    return facts


class TradingProvider:
    def __init__(self, fetch=None, ticker_factory=yahoo_ticker, today=date.today, use_finra: bool = False):
        """use_finra выключен по умолчанию: robots.txt cdn.finra.org запрещает автоматическое
        чтение файлов (проверено на живом запуске)."""
        self.use_finra = use_finra
        if fetch is None:
            from .news import HttpFetcher
            fetcher = HttpFetcher(max_requests=20, delay=0.2)
            fetch = fetcher.get
        self.fetch = fetch
        self.ticker_factory = ticker_factory
        self.today = today
        self.last_report: dict = {}

    def facts(self, ticker: str, as_of: date, bars, cutoff: date | None = None) -> dict:
        """as_of — последний день с ценой; cutoff — граница знаний (день перед целевой датой)."""
        cutoff = cutoff or as_of
        by = {}
        report = {"by_source": by, "errors": []}
        self.last_report = report
        facts = volume_facts(bars)
        by["volume"] = {"label": LABELS["volume"], "status": "ok", "count": len(facts)}

        if not self.use_finra:
            pass
        elif is_us(ticker):
            try:
                found = finra_facts(self.fetch, ticker, cutoff, report["errors"])
                facts.update(found)
                by["finra"] = {"label": LABELS["finra"], "status": "ok", "count": len(found)}
            except Exception as exc:
                by["finra"] = {"label": LABELS["finra"], "status": "ошибка", "count": 0, "error": str(exc)}
        else:
            by["finra"] = {"label": LABELS["finra"], "status": "не применимо", "count": 0,
                           "error": "FINRA публикует данные только по бумагам США"}

        try:
            tk = self.ticker_factory(ticker)
        except Exception as exc:
            tk = None
            report["errors"].append(f"Yahoo: {exc}")

        if tk is None:
            by["options"] = {"label": LABELS["options"], "status": "ошибка", "count": 0}
        elif not as_of <= self.today() <= cutoff:
            by["options"] = {"label": LABELS["options"], "status": "пропущено", "count": 0,
                             "error": f"срез опционов — это «сейчас» ({self.today()}); он используется, только "
                                      f"если сделан между последней ценой ({as_of}) и границей знаний ({cutoff}), "
                                      f"то есть до прогнозной сессии"}
        else:
            try:
                found = options_facts(tk, bars[-1].close, self.today())
                facts.update(found)
                by["options"] = {"label": LABELS["options"], "status": "ok", "count": len(found)}
            except Exception as exc:
                by["options"] = {"label": LABELS["options"], "status": "ошибка", "count": 0, "error": str(exc)}

        if tk is not None:
            try:
                found = short_interest_facts(tk, cutoff)
                facts.update(found)
                by["short_interest"] = {"label": LABELS["short_interest"], "status": "ok", "count": len(found)}
                if not found:
                    by["short_interest"]["note"] = "нет даты отчёта или отчёт позже границы знаний"
            except Exception as exc:
                by["short_interest"] = {"label": LABELS["short_interest"], "status": "ошибка", "count": 0,
                                        "error": str(exc)}
            try:
                found = insider_facts(tk, cutoff)
                facts.update(found)
                by["insiders"] = {"label": LABELS["insiders"], "status": "ok", "count": len(found)}
            except Exception as exc:
                by["insiders"] = {"label": LABELS["insiders"], "status": "ошибка", "count": 0, "error": str(exc)}

        bad = [f"{v['label']}: {v.get('error')}" for v in by.values() if v["status"] == "ошибка"]
        if bad:
            print("Предупреждение: торговля: " + "; ".join(bad[:3]), file=sys.stderr)
        return facts
