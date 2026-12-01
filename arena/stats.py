"""Точность, рейтинг и порог (Q30–Q32).

Точность агента за горизонт h — доля сессий, когда фактическая цена закрытия
попала в его коридор минимум–максимум.
Рейтинг = точность в п.п. минус штраф за нарушения ОТК (Q23).
Агент проходит порог, если точность не ниже 80% и выше базового прогноза (Q32).
"""

from .config import (ACCURACY_THRESHOLD, MIN_SAMPLE, ROLLING_WINDOW,
                     VIOLATION_PENALTY_CAP, VIOLATION_PENALTY_PER)


def all_violations(agent_result: dict) -> list[dict]:
    """Нарушения агента за оба раунда (Q23), без двойного счёта.
    Если спора не было, текущие нарушения и есть нарушения первого раунда."""
    found = list(agent_result.get("violations", []))
    if "round2_rejected" in agent_result:      # текущая запись — раунд 1, плюс отклонённый раунд 2
        found += agent_result["round2_rejected"].get("violations", [])
    elif agent_result.get("debated"):          # текущая запись — раунд 2, плюс раунд 1
        found += agent_result.get("round1", {}).get("violations", [])
    return found


def agent_rating(records: list[dict], agent: str, horizon: int,
                 window: int = ROLLING_WINDOW) -> dict:
    scored = [r for r in records
              if r.get("outcome") and r["horizon"] == horizon
              and r["agents"].get(agent, {}).get("included")]
    scored.sort(key=lambda r: r["target_date"])
    scored = scored[-window:]

    n = len(scored)
    result = {"agent": agent, "horizon": horizon, "n": n}
    if n == 0:
        result.update(accuracy=None, baseline=None, rating=None, violations=0,
                      status="нет данных")
        return result

    hits = sum(bool(r["outcome"]["hit_agent"].get(agent)) for r in scored)
    base_hits = sum(bool(r["outcome"]["hit_baseline"]) for r in scored)
    violations = sum(len(all_violations(r["agents"][agent])) for r in scored)
    accuracy = hits / n
    baseline = base_hits / n
    penalty = min(VIOLATION_PENALTY_CAP, VIOLATION_PENALTY_PER * violations)
    rating = max(0.0, accuracy * 100 - penalty)

    if n < MIN_SAMPLE:
        status = f"мало данных ({n} из {MIN_SAMPLE})"
    elif accuracy >= ACCURACY_THRESHOLD and accuracy > baseline:
        status = "в норме"
    else:
        status = "НИЖЕ ПОРОГА: на модернизацию (решение человека)"

    result.update(accuracy=accuracy, baseline=baseline, rating=rating,
                  violations=violations, status=status)
    return result


def debate_credit(records: list[dict], agent: str, horizon: int | None = None,
                  window: int = ROLLING_WINDOW) -> dict:
    """Заслуги в споре (Q37 А): доля границ (минимум и максимум), которые агент угадал
    ближе всех к фактическому минимуму и максимуму дня. Ничьи делят заслугу между агентами."""
    scored = [r for r in records
              if r.get("outcome") and r["outcome"].get("credit") is not None
              and r["agents"].get(agent, {}).get("included")
              and (horizon is None or r["horizon"] == horizon)]
    scored.sort(key=lambda r: r["target_date"])
    scored = scored[-window:]

    n = len(scored)
    if n == 0:
        return {"agent": agent, "n": 0, "won": 0, "total": 0, "share": None,
                "status": "нет данных"}
    won = sum(agent in r["outcome"]["credit"]["low"] for r in scored) + \
        sum(agent in r["outcome"]["credit"]["high"] for r in scored)
    total = 2 * n
    status = "мало данных" if n < MIN_SAMPLE else "оценка готова"
    return {"agent": agent, "n": n, "won": won, "total": total,
            "share": won / total, "status": status}
