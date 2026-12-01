"""Технические индикаторы и анализ объёмов: считаются из дневных баров, без внешних сайтов.

Все функции получают бары только до даты прогноза (Q15), поэтому безопасны и для прошлых дат.
У каждого факта есть поле label с понятным названием для агента.
"""

import statistics


def _fact(value: float, day, label: str) -> dict:
    return {"value": round(value, 4), "date": day.isoformat(), "label": label}


def ema(values: list[float], n: int) -> list[float]:
    if len(values) < n:
        return []
    k = 2 / (n + 1)
    out = [statistics.mean(values[:n])]
    for v in values[n:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes: list[float], n: int = 14) -> float | None:
    """RSI по Уайлдеру."""
    if len(closes) < n + 1:
        return None
    gains = [max(b - a, 0) for a, b in zip(closes, closes[1:])]
    losses = [max(a - b, 0) for a, b in zip(closes, closes[1:])]
    avg_g, avg_l = statistics.mean(gains[:n]), statistics.mean(losses[:n])
    for g, l in zip(gains[n:], losses[n:]):
        avg_g = (avg_g * (n - 1) + g) / n
        avg_l = (avg_l * (n - 1) + l) / n
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    return 100 - 100 / (1 + avg_g / avg_l)


def macd(closes: list[float]) -> tuple[float, float, float] | None:
    fast, slow = ema(closes, 12), ema(closes, 26)
    if not slow:
        return None
    line = [f - s for f, s in zip(fast[-len(slow):], slow)]
    signal = ema(line, 9)
    if not signal:
        return None
    return line[-1], signal[-1], line[-1] - signal[-1]


def atr(bars, n: int = 14) -> float | None:
    if len(bars) < n + 1:
        return None
    trs = [max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close)) for a, b in zip(bars, bars[1:])]
    value = statistics.mean(trs[:n])
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def technical_rating(bars) -> dict | None:
    """Сводный технический рейтинг по методике, похожей на «Technical Ratings» TradingView,
    но посчитанный нами из собственных котировок: скользящие средние и осцилляторы дают голоса
    +1 (покупать), −1 (продавать) или 0; рейтинг — среднее, от −1 до +1."""
    closes = [b.close for b in bars]
    if len(closes) < 30:
        return None
    close, ma_votes = closes[-1], []
    for n in (10, 20, 30, 50, 100, 200):
        if len(closes) >= n:
            ma_votes.append(1 if close > statistics.mean(closes[-n:]) else -1)
            e = ema(closes, n)
            if e:
                ma_votes.append(1 if close > e[-1] else -1)
    osc = []
    r = rsi(closes)
    if r is not None:
        osc.append(1 if r < 30 else -1 if r > 70 else 0)
    m = macd(closes)
    if m:
        osc.append(1 if m[0] > m[1] else -1)
    window = bars[-14:]
    high, low = max(b.high for b in window), min(b.low for b in window)
    if high > low:
        k = (close - low) / (high - low) * 100
        osc.append(1 if k < 20 else -1 if k > 80 else 0)
    if len(bars) >= 20:
        tp = [(b.high + b.low + b.close) / 3 for b in bars[-20:]]
        mean_tp = statistics.mean(tp)
        dev = statistics.mean(abs(x - mean_tp) for x in tp)
        if dev:
            cci = (tp[-1] - mean_tp) / (0.015 * dev)
            osc.append(1 if cci < -100 else -1 if cci > 100 else 0)
    if len(closes) >= 11:
        osc.append(1 if closes[-1] > closes[-11] else -1)
    ma = statistics.mean(ma_votes) if ma_votes else 0.0
    oscillators = statistics.mean(osc) if osc else 0.0
    total = (ma + oscillators) / 2
    text = ("активно покупать" if total > 0.5 else "покупать" if total > 0.1 else
            "нейтрально" if total >= -0.1 else "продавать" if total >= -0.5 else "активно продавать")
    return {"ma": ma, "osc": oscillators, "total": total, "text": text}


def technical_extra(bars) -> dict:
    """Дополнительные технические факты к уже имеющимся (close, return_5d, sma_20 и т.д.)."""
    closes, day, close = [b.close for b in bars], bars[-1].day, bars[-1].close
    facts = {}
    if len(closes) >= 2:
        facts["return_1d"] = _fact(close / closes[-2] - 1, day, "изменение за последний день")
    if len(closes) >= 61:
        facts["return_60d"] = _fact(close / closes[-61] - 1, day, "изменение за 60 дней")
    value = rsi(closes)
    if value is not None:
        facts["rsi_14"] = _fact(value, day, "RSI(14): выше 70 перекупленность, ниже 30 перепроданность")
    m = macd(closes)
    if m:
        facts["macd"] = _fact(m[0], day, "MACD(12,26)")
        facts["macd_signal"] = _fact(m[1], day, "сигнальная линия MACD(9)")
        facts["macd_hist"] = _fact(m[2], day, "гистограмма MACD: >0 импульс вверх")
    if len(closes) >= 20:
        window = closes[-20:]
        mid, sd = statistics.mean(window), statistics.pstdev(window)
        if sd > 0:
            facts["bollinger_pct_b"] = _fact((close - (mid - 2 * sd)) / (4 * sd), day,
                                             "положение в полосах Боллинджера: 0 нижняя, 1 верхняя")
    value = atr(bars)
    if value is not None and close:
        facts["atr_14_pct"] = _fact(value / close, day, "средний истинный диапазон дня (ATR14) в долях цены")
    for n in (50, 200):
        if len(closes) >= n:
            sma = statistics.mean(closes[-n:])
            facts[f"sma_{n}"] = _fact(sma, day, f"средняя за {n} дней")
            facts[f"close_vs_sma_{n}"] = _fact(close / sma - 1, day, f"цена относительно средней за {n} дней")
    rating = technical_rating(bars)
    if rating:
        facts["tech_rating_total"] = _fact(rating["total"], day,
                                           "сводный технический рейтинг (наш расчёт по методике как у TradingView): "
                                           "+1 активно покупать, −1 активно продавать")
        facts["tech_rating_ma"] = _fact(rating["ma"], day, "рейтинг по скользящим средним (−1…+1)")
        facts["tech_rating_osc"] = _fact(rating["osc"], day, "рейтинг по осцилляторам (−1…+1)")
        facts["tech_rating_text"] = {"value": rating["text"], "date": day.isoformat(),
                                     "label": "сводный технический сигнал словами"}
    year = bars[-252:]
    if len(year) >= 120:
        high, low = max(b.high for b in year), min(b.low for b in year)
        facts["from_52w_high"] = _fact(close / high - 1, day, "расстояние до максимума за год")
        facts["from_52w_low"] = _fact(close / low - 1, day, "расстояние от минимума за год")
    return facts


def volume_facts(bars) -> dict:
    """Торговая активность из объёмов: всплески, объём на росте и падении, накопление/распределение."""
    if len(bars) < 21:
        return {}
    day, facts = bars[-1].day, {}
    vols = [b.volume for b in bars]
    avg20 = statistics.mean(vols[-21:-1])
    if avg20:
        facts["volume_vs_avg_20d"] = _fact(vols[-1] / avg20, day, "объём последнего дня к среднему за 20 дней")
    if len(vols) >= 50:
        avg50 = statistics.mean(vols[-50:])
        if avg50:
            facts["volume_5d_vs_50d"] = _fact(statistics.mean(vols[-5:]) / avg50, day,
                                              "средний объём за 5 дней к среднему за 50 дней")
    recent = list(zip(bars[-21:-1], bars[-20:]))
    up = sum(b.volume for a, b in recent if b.close > a.close)
    down = sum(b.volume for a, b in recent if b.close < a.close)
    if down:
        facts["up_down_volume_20d"] = _fact(up / down, day,
                                            "объём на днях роста к объёму на днях падения за 20 дней (>1 покупатели сильнее)")
    obv = 0.0
    for a, b in recent:
        obv += b.volume if b.close > a.close else -b.volume if b.close < a.close else 0
    if avg20:
        facts["obv_change_20d"] = _fact(obv / (avg20 * 20), day,
                                        "балансовый объём (OBV) за 20 дней, нормированный: >0 накопление")
    clv = [((b.close - b.low) - (b.high - b.close)) / (b.high - b.low) for b in bars[-20:] if b.high > b.low]
    if clv:
        facts["close_location_20d"] = _fact(statistics.mean(clv), day,
                                            "где закрывались дни за 20 дней: +1 у максимума (покупки), −1 у минимума")
    gaps_up = sum(1 for a, b in recent if a.close and b.open / a.close - 1 > 0.02)
    gaps_down = sum(1 for a, b in recent if a.close and b.open / a.close - 1 < -0.02)
    facts["gaps_up_20d"] = _fact(gaps_up, day, "гэпов вверх больше 2% за 20 дней")
    facts["gaps_down_20d"] = _fact(gaps_down, day, "гэпов вниз больше 2% за 20 дней")
    facts["dollar_volume_avg_20d"] = _fact(statistics.mean(b.close * b.volume for b in bars[-20:]), day,
                                           "средний оборот в деньгах за 20 дней")
    return facts
