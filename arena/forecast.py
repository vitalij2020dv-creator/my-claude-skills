"""Оркестратор: прогноз по тикеру на целевую дату.

Поток (Q5, Q6, Q7, Q9, Q14, Q15, Q19, Q34–Q38):
  1. Историю берём только до дня, предшествующего целевой дате (Q15).
  2. Базовый коридор по исторической волатильности — для сравнения (Q7, Q32).
  3. Раунд 1: агенты параллельно предлагают минимум, максимум и оценку (Q4).
  4. Каждый ответ проходит ОТК; при нарушении один перезапуск (Q23).
  5. Раунд 2 спора (Q34 Б): допущенные агенты видят позиции других и могут пересмотреть свои.
     Спор только в живых прогнозах, без backtest (Q38 Б).
  6. Итог: медиана минимумов и максимумов допущенных агентов (Q35 А),
     средняя оценка для вердикта. Критичное нарушение блокирует вердикт (Q24).
  7. Запись в журнал. После сессии — заслуги по каждой границе (Q36 А).
"""

import hashlib
import math
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from . import qc
from .agents import load_agent, logic_check, run_agent_once
from .indicators import technical_extra, volume_facts
from .config import (AGENTS, CORRIDOR_Z, DEBATE_ROUNDS, ENABLE_LOGIC_QC, INDEXES,
                     MAX_AGENT_ATTEMPTS, MAX_HORIZON, REVIEW_SAMPLE_RATE, VERDICT_LEVEL,
                     VOL_LOOKBACK)
from .journal import Journal


def weekdays_between(start: date, end: date) -> int:
    """Число будних дней в (start, end]. Праздники не учитываются — см. README."""
    count, day = 0, start
    while day < end:
        day += timedelta(days=1)
        if day.weekday() < 5:
            count += 1
    return count


def corridor(center: float, sigma_daily: float, horizon: int) -> tuple[float, float]:
    half = CORRIDOR_Z * sigma_daily * math.sqrt(horizon) * center
    return center - half, center + half


def daily_sigma(bars) -> float | None:
    closes = [b.close for b in bars[-(VOL_LOOKBACK + 1):]]
    rets = [math.log(c2 / c1) for c1, c2 in zip(closes, closes[1:]) if c1 > 0 and c2 > 0]
    if len(rets) < 20:
        return None
    return statistics.stdev(rets)


def _fact(value, day: date) -> dict:
    return {"value": round(value, 4), "date": day.isoformat()}


def technical_facts(bars, as_of: date) -> dict:
    closes = [b.close for b in bars]
    facts = {"close": _fact(closes[-1], as_of)}
    if len(closes) >= 6:
        facts["return_5d"] = _fact(closes[-1] / closes[-6] - 1, as_of)
    if len(closes) >= 21:
        facts["return_20d"] = _fact(closes[-1] / closes[-21] - 1, as_of)
        facts["sma_20"] = _fact(statistics.mean(closes[-20:]), as_of)
        facts["avg_volume_20d"] = _fact(statistics.mean(b.volume for b in bars[-20:]), as_of)
    sigma = daily_sigma(bars)
    if sigma is not None:
        facts["volatility_daily"] = _fact(sigma, as_of)
    facts.update(technical_extra(bars))   # RSI, MACD, Боллинджер, ATR, SMA50/200, годовые экстремумы
    return facts


def index_facts(label: str, bars, as_of: date) -> dict:
    closes = [b.close for b in bars]
    facts = {}
    if len(closes) >= 6:
        facts[f"{label}_return_5d"] = _fact(closes[-1] / closes[-6] - 1, as_of)
    if len(closes) >= 21:
        facts[f"{label}_return_20d"] = _fact(closes[-1] / closes[-21] - 1, as_of)
    return facts


def _safe(label: str, func):
    """Вызов поставщика данных: сбой одного не останавливает прогноз, причина видна в консоли."""
    try:
        return func()
    except Exception as exc:
        print(f"Предупреждение: {label} недоступны: {exc}", file=sys.stderr)
        return {}


def build_context(bars, as_of: date, source, start: date, ticker: str = "",
                  fundamentals=None, news=None, macro=None, trading=None, market=None,
                  yahoo_fundamentals=None, cutoff: date | None = None) -> dict:
    """Факты по группам агентов. Группы без источника остаются пустыми (нет данных).
    as_of — последний день с ценой бумаги; cutoff — граница знаний (день перед целевой датой):
    новости, отчёты, сделки и срезы, опубликованные до неё, были известны до прогнозной сессии."""
    cutoff = cutoff or as_of
    context = {group: {} for group in AGENTS}
    context["technical"] = technical_facts(bars, as_of)
    # объёмы считаются из котировок всегда; внешние данные торговли — если включены
    context["trading"] = (_safe("данные торговли", lambda: trading.facts(ticker, as_of, bars, cutoff))
                          if trading is not None else volume_facts(bars)) or volume_facts(bars)
    if fundamentals is not None:
        context["fundamental"].update(_safe(f"фундаментальные данные SEC {ticker}",
                                            lambda: fundamentals.facts(ticker, cutoff)))
    if yahoo_fundamentals is not None:
        context["fundamental"].update(_safe(f"отчёты и аналитики Yahoo {ticker}",
                                            lambda: yahoo_fundamentals.facts(ticker, as_of, cutoff)))
    if macro is not None:
        try:
            context["macro"] = macro.facts(as_of, source, start, cutoff)
        except Exception as exc:
            print(f"Предупреждение: макроданные недоступны: {exc}", file=sys.stderr)
    if news is not None:
        try:
            context["news"] = news.facts(ticker, cutoff)
        except Exception as exc:  # сайт недоступен или раздел новостей не найден
            print(f"Предупреждение: новости {ticker} с сайта компании недоступны: {exc}",
                  file=sys.stderr)
            report = getattr(news, "last_report", None)
            if isinstance(report, dict):
                report.setdefault("errors", []).append(str(exc))
    sector = {}
    for index, label in INDEXES.items():
        index_bars = source.bars(index, start, as_of)
        if index_bars:
            sector.update(index_facts(label, index_bars, as_of))
    if market is not None:
        sector.update(_safe("индексы и ETF отрасли", lambda: market.facts(ticker, bars, as_of, source, start)))
    context["sector"] = sector
    return context


def _own_history(records: list[dict], agent: str) -> dict:
    from . import stats
    rating = stats.agent_rating(records, agent, horizon=1)
    return {"n": rating["n"], "accuracy_pct": None if rating["accuracy"] is None
            else round(rating["accuracy"] * 100, 1), "status": rating["status"]}


def _position(result: dict) -> dict:
    return {"score": result.get("score"), "low": result.get("low"), "high": result.get("high")}


def _snapshot(result: dict) -> dict:
    """Полная запись хода агента в раунде: позиция, аргументы и замечания ОТК.
    Нужна, чтобы показать спор как диалог и не терять нарушения первого раунда."""
    return {**_position(result), "reasoning": result.get("reasoning", ""),
            "past_effect": result.get("past_effect", ""), "cited": result.get("cited", []),
            "violations": result.get("violations", []), "included": result.get("included", False),
            "attempts": result.get("attempts", 0)}


def _run_checked(agent_name: str, ticker, as_of, horizon, facts, history, client,
                 dry_run, close, baseline, debate: dict | None = None, price_date=None) -> dict:
    """as_of здесь — граница знаний (день перед целевой датой): по ней ОТК проверяет ссылки.
    price_date — дата последней цены закрытия."""
    agent = load_agent(agent_name)
    if not facts:  # нет данных — модель не вызываем, нейтральных ответов нет даже в dry-run
        return {"included": False, "status": "нет данных", "score": None, "low": None,
                "high": None, "reasoning": "", "past_effect": "", "cited": [],
                "violations": [], "version": agent.version, "attempts": 0}

    reference = {"close": round(close, 4), "price_date": (price_date or as_of).isoformat(),
                 "knowledge_cutoff": as_of.isoformat(),
                 "baseline_low": round(baseline[0], 4), "baseline_high": round(baseline[1], 4)}
    feedback, raw, violations, attempts = None, {}, [], 0
    for attempts in range(1, MAX_AGENT_ATTEMPTS + 1):
        raw = run_agent_once(agent, ticker, as_of, horizon, facts, history, client,
                             dry_run, feedback, debate, reference)
        if dry_run and raw.get("low") is None:  # в dry-run границы — базовый коридор
            raw["low"], raw["high"] = baseline
            raw["score"] = 0.0
        violations = qc.check_output(raw, as_of, facts, close)
        if (not dry_run and ENABLE_LOGIC_QC and client is not None
                and not qc.has_critical(violations) and raw.get("status") == "ok"):
            for issue in logic_check(agent, raw, facts, client):
                violations.append(qc.violation("logic", qc.MINOR, issue))
        if not violations:
            break
        feedback = violations

    return {
        "included": qc.is_included(raw, violations),
        "status": raw.get("status"),
        "score": raw.get("score"),
        "low": raw.get("low"),
        "high": raw.get("high"),
        "reasoning": raw.get("reasoning", ""),
        "past_effect": raw.get("past_effect", ""),
        "cited": raw.get("cited", []),
        "violations": violations,
        "attempts": attempts,
        "version": agent.version,
    }


def run_debate(results: dict, ticker, as_of, horizon, context, histories, client,
               dry_run, close, baseline, pool, price_date=None) -> int:
    """Раунд спора (Q34). Меняет results на месте. Возвращает число выполненных раундов."""
    active = [g for g, r in results.items() if r["included"]]
    for g in results:
        results[g]["round1"] = _snapshot(results[g])
    if DEBATE_ROUNDS < 2 or len(active) < 2:
        return 1

    futures = {}
    for g in active:
        others = [{"agent": h, **_position(results[h]), "reasoning": results[h]["reasoning"]}
                  for h in active if h != g]
        own = {**_position(results[g]), "reasoning": results[g]["reasoning"]}
        debate = {"round": 2, "own_round1": own, "others": others}
        futures[g] = pool.submit(_run_checked, g, ticker, as_of, horizon, context[g],
                                 histories[g], client, dry_run, close, baseline, debate, price_date)
    for g, future in futures.items():
        second = future.result()
        round1 = results[g]["round1"]
        if second["included"]:
            second["round1"] = round1
            second["debated"] = True
            results[g] = second
        else:  # второй раунд не прошёл ОТК — остаётся позиция первого раунда
            results[g]["debated"] = True
            results[g]["debate_failed"] = True
            results[g]["round2_rejected"] = {
                **_position(second), "reasoning": second.get("reasoning", ""),
                "violations": second["violations"], "attempts": second["attempts"]}
    return DEBATE_ROUNDS


def aggregate(results: dict, close: float, sigma: float, horizon: int) -> dict:
    included = [r for r in results.values() if r["included"]]
    missing = [g for g, r in results.items() if not r["included"]]
    # Критичное нарушение блокирует вердикт в любом раунде, в том числе в отклонённом ответе спора
    blocked = any(qc.has_critical(r["violations"])
                  or qc.has_critical(r.get("round2_rejected", {}).get("violations", []))
                  for r in results.values())

    if included:
        score = statistics.mean(r["score"] for r in included)
        low = statistics.median(r["low"] for r in included)
        high = statistics.median(r["high"] for r in included)
    else:
        score = 0.0
        low, high = corridor(close, sigma, horizon)
    if not low < high:  # медианы сошлись — берём базовый коридор
        low, high = corridor(close, sigma, horizon)

    if blocked:
        label = "заблокирован ОТК"
    elif missing:
        label = "неполный"
    elif score >= VERDICT_LEVEL:
        label = "бычий"
    elif score <= -VERDICT_LEVEL:
        label = "медвежий"
    else:
        label = "нейтральный"

    complete = not blocked and not missing
    return {
        "label": label,
        "score": round(score, 3),
        "low": round(low, 4),
        "high": round(high, 4),
        "method": "медиана предложений агентов",
        "blocked": blocked,
        "complete": complete,
        "missing_groups": missing,
        "recommendation": label if complete else None,
    }


def assign_credit(positions: dict, day_low: float, day_high: float) -> dict:
    """Заслуги по каждой границе (Q36 А): ближе всех к фактическому минимуму и максимуму дня.
    При равенстве заслуга делится между всеми равными."""
    if not positions:
        return {"low": [], "high": []}

    def closest(key: str, target: float) -> list[str]:
        distance = {g: abs(p[key] - target) for g, p in positions.items()}
        best = min(distance.values())
        return sorted(g for g, d in distance.items() if d == best)

    return {"low": closest("low", day_low), "high": closest("high", day_high)}


def _needs_review(ticker: str, target: date, verdict: dict) -> bool:
    if verdict["blocked"]:
        return True
    digest = hashlib.sha256(f"{ticker}{target.isoformat()}".encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF < REVIEW_SAMPLE_RATE


def run_forecast(ticker: str, target: date, source, journal: Journal, client=None,
                 dry_run: bool = False, debate: bool = True, fundamentals=None,
                 news=None, macro=None, trading=None, market=None, yahoo_fundamentals=None) -> dict:
    ticker = ticker.upper()
    if target.weekday() >= 5:
        raise ValueError(f"{target} — выходной день")

    start = target - timedelta(days=400)
    cutoff = target - timedelta(days=1)   # граница знаний: всё, что известно до прогнозной сессии
    bars = source.bars(ticker, start, target - timedelta(days=1))   # Q15: ни дня позже
    if len(bars) < 30:
        raise ValueError(f"недостаточно истории по {ticker}: {len(bars)} баров")
    as_of = bars[-1].day
    horizon = weekdays_between(as_of, target)
    if not 1 <= horizon <= MAX_HORIZON:
        raise ValueError(f"горизонт {horizon} дн. вне диапазона 1–{MAX_HORIZON}")
    sigma = daily_sigma(bars)
    if sigma is None:
        raise ValueError(f"не удалось оценить волатильность {ticker}")

    close = bars[-1].close
    if not (math.isfinite(close) and math.isfinite(sigma)):
        raise ValueError(f"в данных {ticker} пустые значения цены или волатильности")
    base_low, base_high = corridor(close, sigma, horizon)
    baseline = (base_low, base_high)
    context = build_context(bars, as_of, source, start, ticker, fundamentals, news, macro,
                            trading, market, yahoo_fundamentals, cutoff)
    records = journal.records()
    histories = {name: _own_history(records, name) for name in AGENTS}

    with ThreadPoolExecutor(max_workers=len(AGENTS)) as pool:
        futures = {
            name: pool.submit(_run_checked, name, ticker, cutoff, horizon, context[name],
                              histories[name], client, dry_run, close, baseline, None, as_of)
            for name in AGENTS
        }
        results = {name: future.result() for name, future in futures.items()}
        rounds = run_debate(results, ticker, cutoff, horizon, context, histories, client,
                            dry_run, close, baseline, pool, as_of) if debate else 1

    verdict = aggregate(results, close, sigma, horizon)
    record = {
        "ticker": ticker,
        "target_date": target.isoformat(),
        "as_of": as_of.isoformat(),
        "cutoff": cutoff.isoformat(),
        "horizon": horizon,
        "close_as_of": close,
        "sigma_daily": round(sigma, 6),
        "debate_rounds": rounds,
        "baseline": {"low": round(base_low, 4), "high": round(base_high, 4)},
        "agents": results,
        "verdict": verdict,
        "dry_run": dry_run,
        "news_source": getattr(news, "last_report", None) if news is not None else None,
        "macro_source": getattr(macro, "last_report", None) if macro is not None else None,
        "data_sources": {name: getattr(p, "last_report", None) for name, p in
                         (("trading", trading), ("sector", market), ("fundamental", yahoo_fundamentals))
                         if p is not None},
        "needs_review": _needs_review(ticker, target, verdict),
        "outcome": None,
    }
    journal.save(record)
    return record


def score_pending(journal: Journal, source, ticker: str | None = None) -> int:
    """Проверка точности (Q10) и заслуг в споре (Q36): дописывает исход, когда биржа прошла."""
    updated = 0
    for record in journal.records(ticker):
        if record.get("outcome"):
            continue
        target = date.fromisoformat(record["target_date"])
        bars = source.bars(record["ticker"], target, target)
        if not bars:
            continue  # торги ещё не прошли
        bar = bars[0]
        close = bar.close
        included = {g: r for g, r in record["agents"].items() if r["included"]}
        record["outcome"] = {
            "close": close,
            "day_low": bar.low,
            "day_high": bar.high,
            "hit_agent": {g: r["low"] <= close <= r["high"] for g, r in included.items()},
            "hit_baseline": record["baseline"]["low"] <= close <= record["baseline"]["high"],
            "hit_verdict": record["verdict"]["low"] <= close <= record["verdict"]["high"],
            "credit": assign_credit(
                {g: {"low": r["low"], "high": r["high"]} for g, r in included.items()},
                bar.low, bar.high),
        }
        journal.save(record)
        updated += 1
    return updated
