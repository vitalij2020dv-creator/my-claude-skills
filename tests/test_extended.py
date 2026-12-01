"""Тесты расширенных данных: индикаторы, торговля, рынок и сектор, отчёты и аналитики (без сети)."""

import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from arena import forecast as fc  # noqa: E402
from arena import indicators, market, news, trading  # noqa: E402
from arena.data import Bar, CsvPriceSource  # noqa: E402
from arena.journal import Journal  # noqa: E402
from test_arena import _next_weekday, _write_prices  # noqa: E402
from test_news import FakeFetcher  # noqa: E402


def _bars(closes, volumes=None):
    day, out = date(2026, 1, 1), []
    for i, c in enumerate(closes):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        v = volumes[i] if volumes else 1000
        out.append(Bar(day, c, c * 1.01, c * 0.99, c, v))
        day += timedelta(days=1)
    return out


# ---------- индикаторы ----------

def test_rsi_and_macd_follow_trend():
    up = [100 + i for i in range(60)]
    assert indicators.rsi(up) == 100.0
    assert indicators.macd(up)[0] > 0
    down = [200 - i for i in range(60)]
    assert indicators.rsi(down) < 1 and indicators.macd(down)[0] < 0


def test_technical_extra_has_long_term_facts():
    facts = indicators.technical_extra(_bars([100 + (i % 7) for i in range(260)]))
    assert {"rsi_14", "macd_hist", "bollinger_pct_b", "atr_14_pct", "sma_50", "sma_200",
            "close_vs_sma_200", "from_52w_high", "from_52w_low", "return_60d"} <= set(facts)
    assert all("label" in f for f in facts.values())


def test_volume_facts_show_buying_pressure():
    closes, vols = [100.0], [1000]
    for i in range(1, 60):   # рост на большом объёме, падение на малом
        up = i % 2 == 1
        closes.append(closes[-1] * (1.01 if up else 0.995))
        vols.append(3000 if up else 1000)
    facts = indicators.volume_facts(_bars(closes, vols))
    assert facts["up_down_volume_20d"]["value"] > 2
    assert facts["obv_change_20d"]["value"] > 0


# ---------- торговля ----------

FINRA_FILE = "Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n20261127|ORCL|400|0|1000|B,Q,N\n"


def test_finra_ratio_skips_missing_days():
    def fetch(url):
        if url.endswith("20261127.txt") or url.endswith("20261125.txt") or url.endswith("20261124.txt"):
            return FINRA_FILE
        raise OSError("404")   # 26.11 — праздник, файла нет

    facts = trading.finra_facts(fetch, "ORCL", date(2026, 11, 27), [])
    assert facts["short_volume_ratio"]["value"] == 0.4 and facts["short_volume_ratio"]["date"] == "2026-11-27"
    assert facts["short_volume_ratio_avg"]["value"] == 0.4


def _chain():
    calls = pd.DataFrame({"strike": [95.0, 100.0, 105.0], "volume": [10, 20, 30],
                          "openInterest": [100, 200, 300], "impliedVolatility": [0.30, 0.25, 0.28]})
    puts = pd.DataFrame({"strike": [95.0, 100.0, 105.0], "volume": [40, 20, 0],
                         "openInterest": [300, 300, 0], "impliedVolatility": [0.35, 0.27, 0.30]})
    return SimpleNamespace(calls=calls, puts=puts)


class FakeTicker:
    options = ("2026-12-04",)
    info = {"sector": "Technology", "shortName": "Acme Corp"}
    insider_transactions = pd.DataFrame({
        "Start Date": pd.to_datetime(["2026-11-20", "2026-10-01", "2026-12-15"]),
        "Shares": [1000, 500, 9999], "Text": ["Sale at price 100", "Purchase at price 90", "Sale at price 120"]})
    upgrades_downgrades = pd.DataFrame({
        "GradeDate": pd.to_datetime(["2026-11-25", "2026-11-01", "2026-12-20"]),
        "Firm": ["Big Bank", "Small Bank", "Late Bank"], "ToGrade": ["Buy", "Hold", "Sell"],
        "FromGrade": ["Hold", "Buy", "Hold"], "Action": ["up", "down", "down"],
        "currentPriceTarget": [130.0, 100.0, 80.0]}).set_index("GradeDate")
    earnings_dates = pd.DataFrame({
        "Earnings Date": pd.to_datetime(["2026-12-10", "2026-09-10", "2026-06-10"]),
        "EPS Estimate": [1.5, 1.4, 1.3], "Reported EPS": [float("nan"), 1.5, 1.2],
        "Surprise(%)": [float("nan"), 7.1, -7.7]}).set_index("Earnings Date")
    analyst_price_targets = {"mean": 125.0, "low": 90.0, "high": 160.0}

    def option_chain(self, exp):
        return _chain()


def test_options_only_for_todays_session():
    bars = _bars([100.0] * 30)
    as_of = bars[-1].day
    live = trading.TradingProvider(fetch=lambda u: FINRA_FILE, ticker_factory=lambda t: FakeTicker(),
                                   today=lambda: as_of)
    facts = live.facts("ORCL", as_of, bars)
    assert facts["put_call_volume"]["value"] == 1.0           # 60 / 60
    assert abs(facts["implied_volatility_atm"]["value"] - 0.26) < 1e-9
    past = trading.TradingProvider(fetch=lambda u: FINRA_FILE, ticker_factory=lambda t: FakeTicker(),
                                   today=lambda: as_of + timedelta(days=30))
    facts = past.facts("ORCL", as_of, bars)
    assert "put_call_volume" not in facts
    assert past.last_report["by_source"]["options"]["status"] == "пропущено"


def test_insiders_counted_only_before_forecast_date():
    facts = trading.insider_facts(FakeTicker(), date(2026, 11, 30))
    assert facts["insider_sells_90d"]["value"] == 1 and facts["insider_buys_90d"]["value"] == 1
    assert facts["insider_net_shares_90d"]["value"] == -500


def test_canadian_ticker_skips_finra():
    bars = _bars([100.0] * 30)
    provider = trading.TradingProvider(fetch=lambda u: FINRA_FILE, ticker_factory=lambda t: FakeTicker(),
                                       today=lambda: date(2000, 1, 1), use_finra=True)
    provider.facts("SHOP.TO", bars[-1].day, bars)
    assert provider.last_report["by_source"]["finra"]["status"] == "не применимо"


# ---------- фундаментал из Yahoo ----------

def test_earnings_and_analysts_before_forecast_date():
    as_of = date(2026, 11, 30)
    yf = market.YahooFundamentals(ticker_factory=lambda t: FakeTicker(), today=lambda: date(2027, 1, 1))
    facts = yf.facts("ORCL", as_of)
    assert facts["eps_reported_last"]["value"] == 1.5 and facts["eps_reported_last"]["date"] == "2026-09-10"
    assert facts["eps_beats_last4"]["value"] == 1
    assert facts["analyst_upgrades_90d"]["value"] == 1 and facts["analyst_downgrades_90d"]["value"] == 1
    assert facts["analyst_last_action"]["value"] == "Big Bank: Hold → Buy, цель 130"
    assert "analyst_target_mean_now" not in facts          # срез «сейчас» не для прошлой даты
    live = market.YahooFundamentals(ticker_factory=lambda t: FakeTicker(), today=lambda: as_of)
    assert live.facts("ORCL", as_of)["analyst_target_mean_now"]["value"] == 125.0


# ---------- рынок и сектор ----------

def _prices(tmp_path, extra=()):
    folder = tmp_path / "prices"
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0), *extra]:
        _write_prices(folder, ticker, date(2026, 1, 1), days=200, base=base)
    last = date.fromisoformat(
        (folder / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    return CsvPriceSource(folder), last


def test_market_provider_adds_indexes_and_sector_etf(tmp_path):
    source, last = _prices(tmp_path, [("^GSPC", 6000.0), ("^VIX", 18.0), ("XLK", 250.0)])
    bars = source.bars("ABC", date(2025, 10, 1), last)
    provider = market.MarketProvider(ticker_factory=lambda t: FakeTicker())
    facts = provider.facts("ABC", bars, last, source, date(2025, 10, 1))
    assert {"SP500_return_20d", "VIX_level", "relative_to_SP500_20d", "SECTOR_return_20d",
            "relative_to_sector_20d"} <= set(facts)
    assert provider.last_report["by_source"]["sector_etf"]["label"] == "ETF отрасли XLK"


# ---------- новые новостные ленты ----------

CNBC_RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Acme and Oracle sign cloud deal</title><link>https://www.cnbc.com/1</link>
<pubDate>Fri, 27 Nov 2026 12:00:00 GMT</pubDate></item>
<item><title>Fed holds rates steady</title><link>https://www.cnbc.com/2</link>
<pubDate>Fri, 27 Nov 2026 13:00:00 GMT</pubDate></item></channel></rss>"""


def test_business_feeds_keep_only_company_mentions(tmp_path):
    pages = {news.BUSINESS_FEEDS["CNBC"]: CNBC_RSS}
    provider = news.NewsProvider(FakeFetcher(pages), sources_path=tmp_path / "none.json",
                                 website_lookup=lambda t: None, extra=("business_rss", "nasdaq"),
                                 name_lookup=lambda t: "Oracle Corporation")
    facts = provider.facts("ORCL", date(2026, 11, 30))
    assert [f["value"] for f in facts.values()] == ["Acme and Oracle sign cloud deal"]
    assert facts["news_1"]["source"] == "CNBC"
    provider.facts("SHOP.TO", date(2026, 11, 30))
    assert provider.last_report["by_source"]["nasdaq"]["status"] == "не применимо"


# ---------- всё вместе ----------

def test_full_forecast_with_extended_data(tmp_path):
    source, last = _prices(tmp_path, [("^GSPC", 6000.0), ("^VIX", 18.0), ("XLK", 250.0)])
    target = _next_weekday(last)
    factory = lambda t: FakeTicker()  # noqa: E731
    rec = fc.run_forecast("ABC", target, source, Journal(tmp_path / "d"), dry_run=True,
                          trading=trading.TradingProvider(fetch=lambda u: FINRA_FILE.replace("ORCL", "ABC"),
                                                          ticker_factory=factory, today=lambda: last),
                          market=market.MarketProvider(ticker_factory=factory),
                          yahoo_fundamentals=market.YahooFundamentals(ticker_factory=factory, today=lambda: last))
    included = sorted(n for n, r in rec["agents"].items() if r["included"])
    assert included == ["fundamental", "sector", "technical", "trading"]
    assert set(rec["data_sources"]) == {"trading", "sector", "fundamental"}
    assert rec["data_sources"]["trading"]["by_source"]["options"]["status"] == "ok"


def test_technical_rating_matches_trend():
    up = indicators.technical_rating(_bars([100 + i * 0.5 for i in range(250)]))
    down = indicators.technical_rating(_bars([300 - i * 0.5 for i in range(250)]))
    assert up["ma"] == 1 and up["total"] > 0.1 and up["text"] in ("покупать", "активно покупать")
    assert down["ma"] == -1 and down["total"] < -0.1
    facts = indicators.technical_extra(_bars([100 + i * 0.5 for i in range(250)]))
    assert facts["tech_rating_text"]["value"] == up["text"]


def test_finra_unreachable_is_an_error_not_empty_success():
    def fetch(url):
        raise OSError("403 proxy")

    bars = _bars([100.0] * 30)
    provider = trading.TradingProvider(fetch=fetch, ticker_factory=lambda t: FakeTicker(),
                                       today=lambda: date(2000, 1, 1), use_finra=True)
    provider.facts("ORCL", bars[-1].day, bars)
    assert provider.last_report["by_source"]["finra"]["status"] == "ошибка"



def test_finra_off_by_default_and_short_interest_from_yahoo():
    import datetime as dt

    class Ticker(FakeTicker):
        info = {"sector": "Technology", "dateShortInterest": dt.datetime(2026, 11, 14, 12).timestamp(),
                "shortPercentOfFloat": 0.021, "shortRatio": 1.8, "sharesShort": 33e6, "sharesShortPriorMonth": 30e6}

    calls = []
    bars = _bars([100.0] * 30)
    provider = trading.TradingProvider(fetch=lambda u: calls.append(u), ticker_factory=lambda t: Ticker(),
                                       today=lambda: date(2000, 1, 1))
    facts = provider.facts("ORCL", bars[-1].day, bars, cutoff=date(2026, 11, 29))
    assert not calls and "finra" not in provider.last_report["by_source"]       # FINRA не трогаем
    assert facts["short_percent_float"]["value"] == 0.021 and facts["short_percent_float"]["date"] == "2026-11-14"
    assert abs(facts["short_interest_change_month"]["value"] - 0.1) < 1e-9
    # отчёт позже границы знаний не берём
    assert trading.short_interest_facts(Ticker(), date(2026, 11, 10)) == {}
