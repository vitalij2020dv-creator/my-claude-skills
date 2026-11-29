"""Оркестратор: прогноз по тикеру на целевую дату (Q5, Q6, Q7, Q9, Q14, Q15, Q19).

Поток:
  1. Берём историю только до дня, предшествующего целевой дате (point-in-time, Q15).
  2. Строим базовый коридор по исторической волатильности (Q7).
  3. Собираем факты по группам и параллельно запускаем агентов (Q4).
  4. Каждый ответ проходит ОТК; при нарушении — один перезапуск (Q23).
  5. Вердикт: средняя оценка и сдвиг коридора по допущенным агентам (Q9).
     Нехватка групп — вердикт «неполный» без рекомендации (Q19).
     Критичное нарушение — вердикт заблокирован (Q24).
  6. Запись в журнал; часть прогнозов помечается на человеческую проверку (Q29).
"""

import hashlib
import math
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from . import qc, stats
from .agents import load_agent, logic_check, run_agent_once
from .config import (AGENTS, CORRIDOR_Z, ENABLE_LOGIC_QC, INDEXES, MAX_AGENT_ATTEMPTS,
                     MAX_HORIZON, REVIEW_SAMPLE_RATE, VERDICT_LEVEL, VOL_LOOKBACK)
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
    return facts


def index_facts(label: str, bars, as_of: date) -> dict:
    closes = [b.close for b in bars]
    facts = {}
    if len(closes) >= 6:
        facts[f"{label}_return_5d"] = _fact(closes[-1] / closes[-6] - 1, as_of)
    if len(closes) >= 21:
        facts[f"{label}_return_20d"] = _fact(closes[-1] / closes[-21] - 1, as_of)
    return facts


def build_context(ticker: str, bars, as_of: date, source, start: date) -> dict:
    """Факты по группам агентов. Группы без источника остаются пустыми (нет данных)."""
    context = {group: {} for group in AGENTS}
    context["technical"] = technical_facts(bars, as_of)
    sector = {}
    for index, label in INDEXES.items():
        index_bars = source.bars(index, start, as_of)
        if index_bars:
            sector.update(index_facts(label, index_bars, as_of))
    context["sector"] = sector
    return context


def _own_history(records: list[dict], agent: str) -> dict:
    rating = stats.agent_rating(records, agent, horizon=1)
    return {"n": rating["n"], "accuracy_pct": None if rating["accuracy"] is None
            else round(rating["accuracy"] * 100, 1), "status": rating["status"]}


def _run_checked(agent_name: str, ticker, as_of, horizon, facts, history, client,
                 dry_run, close) -> dict:
    agent = load_agent(agent_name)
    if not facts:  # нет данных — не вызываем модель и не выдаём нейтральный ответ даже в dry-run
        return {"included": False, "status": "нет данных", "score": None, "adjust": None,
                "reasoning": "", "past_effect": "", "cited": [], "violations": [],
                "version": agent.version, "attempts": 0}

    feedback, raw, violations = None, {}, []
    attempts = 0
    for attempts in range(1, MAX_AGENT_ATTEMPTS + 1):
        raw = run_agent_once(agent, ticker, as_of, horizon, facts, history, client,
                             dry_run, feedback)
        violations = qc.check_output(raw, as_of, facts)
        if not dry_run and ENABLE_LOGIC_QC and client is not None and not qc.has_critical(violations) \
                and raw.get("status") == "ok":
            for issue in logic_check(agent, raw, facts, client):
                violations.append(qc.violation("logic", qc.MINOR, issue))
        if not violations:
            break
        feedback = violations

    included = qc.is_included(raw, violations)
    center_price = close * (1 + raw["adjust"]) if included else close
    return {
        "included": included,
        "status": raw.get("status"),
        "score": raw.get("score"),
        "adjust": raw.get("adjust"),
        "reasoning": raw.get("reasoning", ""),
        "past_effect": raw.get("past_effect", ""),
        "cited": raw.get("cited", []),
        "violations": violations,
        "attempts": attempts,
        "version": agent.version,
        "center": center_price,
    }


def aggregate(results: dict, close: float, sigma: float, horizon: int) -> dict:
    included = [r for r in results.values() if r["included"]]
    missing = [g for g, r in results.items() if not r["included"]]
    blocked = any(qc.has_critical(r["violations"]) for r in results.values())

    if included:
        score = statistics.mean(r["score"] for r in included)
        adjust = statistics.mean(r["adjust"] for r in included)
    else:
        score, adjust = 0.0, 0.0
    low, high = corridor(close * (1 + adjust), sigma, horizon)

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
        "blocked": blocked,
        "complete": complete,
        "missing_groups": missing,
        "recommendation": label if complete else None,
    }


def _needs_review(ticker: str, target: date, verdict: dict) -> bool:
    if verdict["blocked"]:
        return True
    digest = hashlib.sha256(f"{ticker}{target.isoformat()}".encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF < REVIEW_SAMPLE_RATE


def run_forecast(ticker: str, target: date, source, journal: Journal,
                 client=None, dry_run: bool = False) -> dict:
    ticker = ticker.upper()
    if target.weekday() >= 5:
        raise ValueError(f"{target} — выходной день")

    start = target - timedelta(days=400)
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
    base_low, base_high = corridor(close, sigma, horizon)
    context = build_context(ticker, bars, as_of, source, start)
    records = journal.records()
    histories = {name: _own_history(records, name) for name in AGENTS}

    with ThreadPoolExecutor(max_workers=len(AGENTS)) as pool:
        futures = {
            name: pool.submit(_run_checked, name, ticker, as_of, horizon, context[name],
                              histories[name], client, dry_run, close)
            for name in AGENTS
        }
        results = {name: future.result() for name, future in futures.items()}

    for result in results.values():
        if result["included"] and result["center"] is not None:
            result["low"], result["high"] = corridor(result["center"], sigma, horizon)

    verdict = aggregate(results, close, sigma, horizon)
    record = {
        "ticker": ticker,
        "target_date": target.isoformat(),
        "as_of": as_of.isoformat(),
        "horizon": horizon,
        "close_as_of": close,
        "sigma_daily": round(sigma, 6),
        "baseline": {"low": round(base_low, 4), "high": round(base_high, 4)},
        "agents": results,
        "verdict": verdict,
        "dry_run": dry_run,
        "needs_review": _needs_review(ticker, target, verdict),
        "outcome": None,
    }
    journal.save(record)
    return record


def score_pending(journal: Journal, source, ticker: str | None = None) -> int:
    """Проверка точности (Q10): дописывает фактический исход в прогнозы, у которых он уже есть."""
    updated = 0
    for record in journal.records(ticker):
        if record.get("outcome"):
            continue
        target = date.fromisoformat(record["target_date"])
        bars = source.bars(record["ticker"], target, target)
        if not bars:
            continue  # торги ещё не прошли
        close = bars[0].close
        hit_agent = {name: r["low"] <= close <= r["high"]
                     for name, r in record["agents"].items() if r["included"]}
        record["outcome"] = {
            "close": close,
            "hit_agent": hit_agent,
            "hit_baseline": record["baseline"]["low"] <= close <= record["baseline"]["high"],
            "hit_verdict": (record["verdict"]["low"] <= close <= record["verdict"]["high"]),
        }
        journal.save(record)
        updated += 1
    return updated
