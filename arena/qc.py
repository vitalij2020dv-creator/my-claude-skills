"""Отдел технического контроля (ОТК): проверка работы агентов (Q21–Q24).

Критичные нарушения блокируют вердикт (Q24 В):
  - lookahead  — агент сослался на данные позже даты прогноза;
  - fabricated — агент сослался на факт, которого нет в переданных данных;
Минорные (не блокируют вердикт): format, logic.
"""

from datetime import date

from .config import MAX_MOVE

CRITICAL = "critical"
MINOR = "minor"


def violation(code: str, severity: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "detail": detail}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check_output(raw: dict, as_of: date, facts: dict, close: float | None = None) -> list[dict]:
    """Детерминированная проверка: формат, границы, даты и факты (сверка с данными)."""
    found = []
    if raw.get("status") == "invalid":
        found.append(violation("format", MINOR, "ответ не разобран как JSON"))
    else:
        score, low, high = raw.get("score"), raw.get("low"), raw.get("high")
        if not _is_number(score) or not -1 <= score <= 1:
            found.append(violation("format", MINOR, "оценка должна быть числом от -1 до 1"))
        if not _is_number(low) or not _is_number(high):
            found.append(violation("format", MINOR, "минимум и максимум должны быть числами"))
        elif not low < high:
            found.append(violation("format", MINOR, "минимум должен быть меньше максимума"))
        elif close:
            for name, bound in (("минимум", low), ("максимум", high)):
                if abs(bound / close - 1) > MAX_MOVE:
                    found.append(violation("bounds", MINOR,
                                           f"{name} дальше ±{MAX_MOVE:.0%} от цены закрытия"))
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
    """В вердикт попадает агент с числовыми оценкой и границами (минимум < максимум),
    границы в допустимом коридоре и без критичных нарушений."""
    numeric = (_is_number(raw.get("score")) and _is_number(raw.get("low"))
               and _is_number(raw.get("high")) and raw["low"] < raw["high"])
    out_of_range = any(v["code"] == "bounds" for v in violations)
    return numeric and not out_of_range and not has_critical(violations)


def has_critical(violations: list[dict]) -> bool:
    return any(v["severity"] == CRITICAL for v in violations)
