"""Дополнительные данные для агентов «Рынок и сектор» и «Фундаменталист» (бесплатно, Yahoo).

Рынок и сектор: S&P 500, Dow, Russell 2000, VIX, ETF отрасли компании и сила акции относительно
отрасли и рынка. Ряды берутся через тот же источник котировок, только до даты прогноза.

Фундаменталист: история отчётов (прогноз и факт EPS, сюрпризы) и действия аналитиков
(повышения, понижения, целевые цены) с датами — только до даты прогноза. Текущие целевые цены
аналитиков — срез «сейчас», поэтому используются только для прогноза на следующую сессию.
"""

import sys
from datetime import date, timedelta

from .trading import number, records, to_date, yahoo_ticker

BROAD_INDEXES = {"^GSPC": ("SP500", "S&P 500"), "^DJI": ("DOW", "Dow Jones"),
                 "^RUT": ("RUSSELL2000", "Russell 2000"), "^VIX": ("VIX", "индекс страха VIX")}
SECTOR_ETF_US = {
    "Technology": "XLK", "Energy": "XLE", "Financial Services": "XLF", "Healthcare": "XLV",
    "Industrials": "XLI", "Consumer Cyclical": "XLY", "Consumer Defensive": "XLP", "Utilities": "XLU",
    "Real Estate": "XLRE", "Basic Materials": "XLB", "Communication Services": "XLC",
}
SECTOR_ETF_CA = {  # секторные ETF iShares S&P/TSX Capped
    "Technology": "XIT.TO", "Energy": "XEG.TO", "Financial Services": "XFN.TO", "Basic Materials": "XMA.TO",
    "Real Estate": "XRE.TO", "Utilities": "XUT.TO", "Healthcare": "XHC.TO", "Industrials": "ZIN.TO",
}
ANALYST_DAYS = 90


def _fact(value, day: date, label: str) -> dict:
    return {"value": round(value, 4) if isinstance(value, float) else value,
            "date": day.isoformat(), "label": label}


def _returns(bars, prefix: str, label: str) -> dict:
    closes, day, out = [b.close for b in bars], bars[-1].day, {}
    if len(closes) >= 6:
        out[f"{prefix}_return_5d"] = _fact(closes[-1] / closes[-6] - 1, day, f"{label}: изменение за 5 дней")
    if len(closes) >= 21:
        out[f"{prefix}_return_20d"] = _fact(closes[-1] / closes[-21] - 1, day, f"{label}: изменение за 20 дней")
    return out


class MarketProvider:
    def __init__(self, ticker_factory=yahoo_ticker, sources: dict | None = None):
        self.ticker_factory = ticker_factory
        self.sources = {k.upper(): v for k, v in (sources or {}).items()}
        self.last_report: dict = {}

    def sector_etf(self, ticker: str) -> tuple[str | None, str | None]:
        conf = self.sources.get(ticker.upper(), {})
        if conf.get("sector_etf"):
            return conf["sector_etf"], conf.get("sector")
        info = getattr(self.ticker_factory(ticker), "info", None) or {}
        sector = info.get("sector")
        table = SECTOR_ETF_CA if ticker.upper().endswith(".TO") else SECTOR_ETF_US
        return table.get(sector), sector

    def facts(self, ticker: str, bars, as_of: date, source, start: date) -> dict:
        by, facts = {}, {}
        self.last_report = {"by_source": by, "errors": []}
        stock20 = bars[-1].close / bars[-21].close - 1 if len(bars) >= 21 else None

        count = 0
        for symbol, (prefix, label) in BROAD_INDEXES.items():
            try:
                index_bars = source.bars(symbol, start, as_of)
            except Exception:
                index_bars = []
            if not index_bars:
                continue
            count += 1
            if prefix == "VIX":
                facts["VIX_level"] = _fact(index_bars[-1].close, index_bars[-1].day,
                                           "индекс страха VIX: выше 25 — рынок нервничает")
            facts.update(_returns(index_bars, prefix, label))
            if prefix == "SP500" and stock20 is not None and len(index_bars) >= 21:
                rel = stock20 - (index_bars[-1].close / index_bars[-21].close - 1)
                facts["relative_to_SP500_20d"] = _fact(rel, bars[-1].day, "акция минус S&P 500 за 20 дней")
        by["indexes"] = {"label": "индексы S&P 500, Dow, Russell, VIX", "status": "ok" if count else "ошибка",
                         "count": count}

        try:
            etf, sector = self.sector_etf(ticker)
            if not etf:
                by["sector_etf"] = {"label": "ETF отрасли", "status": "нет данных", "count": 0,
                                    "error": f"отрасль не определена ({sector or 'нет данных Yahoo'})"}
            else:
                etf_bars = source.bars(etf, start, as_of)
                if etf_bars:
                    facts.update(_returns(etf_bars, "SECTOR", f"отраслевой ETF {etf} ({sector or 'отрасль'})"))
                    if stock20 is not None and len(etf_bars) >= 21:
                        rel = stock20 - (etf_bars[-1].close / etf_bars[-21].close - 1)
                        facts["relative_to_sector_20d"] = _fact(rel, bars[-1].day,
                                                                f"акция минус отраслевой ETF {etf} за 20 дней")
                by["sector_etf"] = {"label": f"ETF отрасли {etf}", "status": "ok" if etf_bars else "ошибка",
                                    "count": 1 if etf_bars else 0}
        except Exception as exc:
            by["sector_etf"] = {"label": "ETF отрасли", "status": "ошибка", "count": 0, "error": str(exc)}
        return facts


class YahooFundamentals:
    def __init__(self, ticker_factory=yahoo_ticker, today=date.today):
        self.ticker_factory = ticker_factory
        self.today = today
        self.last_report: dict = {}

    def facts(self, ticker: str, as_of: date, cutoff: date | None = None) -> dict:
        """as_of — последний день с ценой; cutoff — граница знаний (день перед целевой датой)."""
        cutoff = cutoff or as_of
        by, facts = {}, {}
        self.last_report = {"by_source": by, "errors": []}
        tk = self.ticker_factory(ticker)

        try:   # история отчётов
            rows = []
            for r in records(getattr(tk, "earnings_dates", None)):
                day = to_date(r.get("Earnings Date") or r.get("index") or r.get("Date"))
                reported = number(r.get("Reported EPS"))
                if day and day <= cutoff and reported is not None:
                    rows.append((day, number(r.get("EPS Estimate")), reported, number(r.get("Surprise(%)"))))
            rows.sort(reverse=True)
            if rows:
                day, est, rep, surprise = rows[0]
                facts["eps_reported_last"] = _fact(rep, day, "прибыль на акцию в последнем отчёте")
                if est is not None:
                    facts["eps_estimate_last"] = _fact(est, day, "прогноз аналитиков EPS к последнему отчёту")
                if surprise is not None:
                    facts["eps_surprise_pct_last"] = _fact(surprise, day, "сюрприз последнего отчёта, %")
                last4 = [r for r in rows[:4] if r[1] is not None]
                if last4:
                    facts["eps_beats_last4"] = _fact(sum(1 for r in last4 if r[2] > r[1]), day,
                                                     f"сколько из последних {len(last4)} отчётов лучше прогноза")
            by["earnings"] = {"label": "отчёты (Yahoo)", "status": "ok", "count": min(len(rows), 4)}
        except Exception as exc:
            by["earnings"] = {"label": "отчёты (Yahoo)", "status": "ошибка", "count": 0, "error": str(exc)}

        try:   # действия аналитиков
            oldest = cutoff - timedelta(days=ANALYST_DAYS)
            acts = []
            for r in records(getattr(tk, "upgrades_downgrades", None)):
                day = to_date(r.get("GradeDate") or r.get("index"))
                if day and oldest <= day <= cutoff:
                    acts.append((day, r))
            acts.sort(key=lambda x: x[0], reverse=True)
            if acts:
                last_day = acts[0][0]
                ups = sum(1 for _, r in acts if str(r.get("Action")).lower() == "up")
                downs = sum(1 for _, r in acts if str(r.get("Action")).lower() == "down")
                facts["analyst_upgrades_90d"] = _fact(ups, last_day, "повышений рейтинга аналитиками за 90 дней")
                facts["analyst_downgrades_90d"] = _fact(downs, last_day, "понижений рейтинга за 90 дней")
                targets = [number(r.get("currentPriceTarget")) for _, r in acts]
                targets = [t for t in targets if t]
                if targets:
                    facts["analyst_target_avg_90d"] = _fact(sum(targets) / len(targets), last_day,
                                                            "средняя целевая цена в действиях аналитиков за 90 дней")
                day, r = acts[0]
                text = f"{r.get('Firm', '')}: {r.get('FromGrade') or '—'} → {r.get('ToGrade') or '—'}"
                if number(r.get("currentPriceTarget")):
                    text += f", цель {number(r.get('currentPriceTarget')):g}"
                facts["analyst_last_action"] = {"value": text, "date": day.isoformat(),
                                                "label": "последнее действие аналитиков"}
            by["analysts"] = {"label": "аналитики (Yahoo)", "status": "ok", "count": len(acts)}
        except Exception as exc:
            by["analysts"] = {"label": "аналитики (Yahoo)", "status": "ошибка", "count": 0, "error": str(exc)}

        if as_of <= self.today() <= cutoff:   # срез «сейчас» — только если он сделан до прогнозной сессии
            try:
                pt = getattr(tk, "analyst_price_targets", None) or {}
                for key, label in (("mean", "средняя"), ("low", "минимальная"), ("high", "максимальная")):
                    if number(pt.get(key)):
                        facts[f"analyst_target_{key}_now"] = _fact(number(pt[key]), self.today(),
                                                                   f"{label} целевая цена аналитиков (сейчас)")
            except Exception as exc:
                self.last_report["errors"].append(f"целевые цены: {exc}")
        bad = [f"{v['label']}: {v.get('error')}" for v in by.values() if v["status"] == "ошибка"]
        if bad:
            print("Предупреждение: фундаментал (Yahoo): " + "; ".join(bad), file=sys.stderr)
        return facts
