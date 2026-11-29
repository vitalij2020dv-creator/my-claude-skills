"""Отдел технического контроля (ОТК): проверка работы агентов (Q21–Q24).

Критичные нарушения блокируют вердикт (Q24 В):
  - lookahead  — агент сослался на данные позже даты прогноза;
  - fabricated — агент сослался на факт, которого нет в переданных данных;
Минорные (не блокируют вердикт): format, logic.
"""

from datetime import date

from .config import MAX_ADJUST

CRITICAL = "critical"
MINOR = "minor"


def violation(code: str, severity: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "detail": detail}


def check_output(raw: dict, as_of: date, facts: dict) -> list[dict]:
    """Детерминированная проверка: формат, даты и факты (сверка с журналом данных)."""
    found = []
    if raw.get("status") == "invalid":
        found.append(violation("format", MINOR, "ответ не разобран как JSON"))

    score, adjust = raw.get("score"), raw.get("adjust")
    if raw.get("status") != "invalid":
        if not isinstance(score, (int, float)) or not -1 <= score <= 1:
            found.append(violation("format", MINOR, "оценка должна быть числом от -1 до 1"))
        if not isinstance(adjust, (int, float)) or abs(adjust) > MAX_ADJUST:
            found.append(violation("format", MINOR, f"сдвиг должен быть в пределах ±{MAX_ADJUST}"))
    if not str(raw.get("reasoning", "")).strip():
        found.append(violation("format", MINOR, "пустое обоснование"))

    for cite in raw.get("cited") or []:
        name, day_text = cite.get("name"), cite.get("date")
        try:
            cited_day = date.fromisoformat(str(day_text))
        except ValueError:
            found.append(violation("format", MINOR, f"неверная дата у факта «{name}»"))
            continue
        if cited_day > as_of:
            found.append(violation("lookahead", CRITICAL,
                                   f"факт «{name}» датирован {day_text}, позже {as_of}"))
            continue
        known = facts.get(name)
        if known is None or known["date"] != day_text:
            found.append(violation("fabricated", CRITICAL,
                                   f"факта «{name}» на {day_text} нет в переданных данных"))
        elif "value" in cite and cite["value"] != known["value"]:
            found.append(violation("fabricated", CRITICAL,
                                   f"значение «{name}» не совпадает с данными"))
    return found


def is_included(raw: dict, violations: list[dict]) -> bool:
    """Агент попадает в вердикт, если есть числовые оценки и нет критичных нарушений."""
    numeric = isinstance(raw.get("score"), (int, float)) and isinstance(raw.get("adjust"), (int, float))
    return numeric and not any(v["severity"] == CRITICAL for v in violations)


def has_critical(violations: list[dict]) -> bool:
    return any(v["severity"] == CRITICAL for v in violations)
