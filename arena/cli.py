"""Командная строка платформы (Q11).

  python run.py forecast AAPL 2026-12-15 [--dry-run] [--prices yahoo|csv:DIR]
  python run.py score [--ticker AAPL] [--prices ...]
  python run.py report [--ticker AAPL]
  python run.py backtest AAPL --start 2026-01-05 --end 2026-03-31 --every 5 [--dry-run]
  python run.py serve [--port 8000]        # сайт: http://127.0.0.1:8000
"""

import argparse
import sys
from datetime import date, timedelta

from . import forecast as fc
from . import stats
from .config import AGENTS, ACCURACY_THRESHOLD, DATA_DIR
from .data import make_source
from .journal import Journal


def _fundamentals(name: str | None):
    if name == "sec":
        from .fundamentals import EdgarClient
        return EdgarClient()
    return None


def _news(name: str | None):
    if name == "site":
        from .news import NewsProvider
        return NewsProvider()
    return None


def _macro(enabled: bool):
    if enabled:
        from .macro import MacroProvider
        return MacroProvider()
    return None


def _extended(enabled: bool) -> dict:
    """Расширенные данные: FINRA, опционы, инсайдеры, индексы и ETF отрасли, отчёты и аналитики."""
    if not enabled:
        return {}
    import json
    from .config import ROOT
    from .market import MarketProvider, YahooFundamentals
    from .trading import TradingProvider
    path = ROOT / "sources.json"
    sources = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {"trading": TradingProvider(), "market": MarketProvider(sources=sources),
            "yahoo_fundamentals": YahooFundamentals()}


def _client(dry_run: bool):
    if dry_run:
        return None
    import anthropic
    return anthropic.Anthropic()


def _print_forecast(rec: dict) -> None:
    v = rec["verdict"]
    print(f"\n{rec['ticker']} на {rec['target_date']} "
          f"(последние данные: {rec['as_of']}, горизонт {rec['horizon']} дн.)")
    print(f"Вердикт: {v['label']}   оценка: {v['score']:+.2f}")
    print(f"Прогноз цены: минимум {v['low']:.2f} — максимум {v['high']:.2f} "
          f"(базовый коридор {rec['baseline']['low']:.2f}–{rec['baseline']['high']:.2f})")
    if v["missing_groups"]:
        print(f"Нет данных или исключены: {', '.join(v['missing_groups'])}")
    print(f"Раундов спора: {rec.get('debate_rounds', 1)}")
    print("\nАгенты (минимум — максимум после спора):")
    for name, r in rec["agents"].items():
        flag = "в вердикте" if r["included"] else "исключён"
        score = "—" if r["score"] is None else f"{r['score']:+.2f}"
        bounds = "—" if r["low"] is None else f"{r['low']:.2f} — {r['high']:.2f}"
        changed = " (изменил позицию)" if r.get("round1") and r["included"] and \
            (r["round1"]["low"], r["round1"]["high"]) != (r["low"], r["high"]) else ""
        print(f"  {name:<12} {flag:<10} оценка {score:>6}  {bounds}{changed}  версия {r['version']}")
        if r["violations"]:
            for viol in r["violations"]:
                print(f"      ОТК [{viol['severity']}] {viol['code']}: {viol['detail']}")
    if rec["needs_review"]:
        print("\nТребует проверки человеком (ОТК заблокировал или выборка, Q29).")


def cmd_forecast(args) -> int:
    journal = Journal(DATA_DIR)
    source = make_source(args.prices)
    target = date.fromisoformat(args.date)
    rec = fc.run_forecast(args.ticker, target, source, journal,
                          client=_client(args.dry_run), dry_run=args.dry_run,
                          fundamentals=_fundamentals(args.fundamentals),
                          news=_news("site" if args.full else args.news),
                          macro=_macro(args.macro or args.full),
                          **_extended(args.extended or args.full))
    _print_forecast(rec)
    return 0


def cmd_score(args) -> int:
    journal = Journal(DATA_DIR)
    n = fc.score_pending(journal, make_source(args.prices), args.ticker)
    print(f"Обновлено прогнозов с фактическим исходом: {n}")
    return 0


def cmd_report(args) -> int:
    records = Journal(DATA_DIR).records(args.ticker)
    scored = [r for r in records if r.get("outcome")]
    print(f"Прогнозов в журнале: {len(records)}, с исходом: {len(scored)}, "
          f"на проверку человеком: {sum(r['needs_review'] for r in records)}")
    print(f"Порог точности: {ACCURACY_THRESHOLD:.0%} и выше базового прогноза\n")
    print(f"{'агент':<12}{'гор.':>5}{'n':>5}{'точн.':>8}{'база':>8}{'рейтинг':>9}  статус")
    for name in AGENTS:
        for horizon in range(1, 6):
            r = stats.agent_rating(records, name, horizon)
            if r["n"] == 0:
                continue
            print(f"{name:<12}{horizon:>5}{r['n']:>5}{r['accuracy']:>8.0%}{r['baseline']:>8.0%}"
                  f"{r['rating']:>9.1f}  {r['status']}")

    print(f"\n{'агент':<12}{'заслуги в споре':>30}")
    for name in AGENTS:
        c = stats.debate_credit(records, name)
        if c["n"]:
            print(f"{name:<12}{c['won']:>3} из {c['total']:<3} границ ({c['share']:.0%})  "
                  f"сессий {c['n']}, {c['status']}")
    return 0


def cmd_backtest(args) -> int:
    """Прогоны на прошлые даты: агенты запускаются на выборке дней (Q14 В, каждый N-й будний)."""
    journal = Journal(DATA_DIR)
    source = make_source(args.prices)
    client = _client(args.dry_run)
    day, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    done, step = 0, 0
    while day <= end:
        if day.weekday() < 5:
            if step % args.every == 0:
                try:
                    rec = fc.run_forecast(args.ticker, day, source, journal,
                                          client=client, dry_run=args.dry_run)
                    done += 1
                    print(f"{day}: {rec['verdict']['label']}")
                except ValueError as exc:
                    print(f"{day}: пропуск ({exc})")
            step += 1
        day += timedelta(days=1)
    print(f"Прогнозов выполнено: {done}. Затем запустите: python run.py score --ticker {args.ticker}")
    return 0


def cmd_serve(args) -> int:
    from .web import serve
    serve(args.port, args.prices)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arena", description="Платформа анализа акций")
    sub = parser.add_subparsers(dest="command", required=True)

    f = sub.add_parser("forecast", help="прогноз на дату")
    f.add_argument("ticker")
    f.add_argument("date", help="целевая дата YYYY-MM-DD")
    f.add_argument("--dry-run", action="store_true", help="без вызова модели")
    f.add_argument("--prices", default="yahoo", help="yahoo или csv:/папка")
    f.add_argument("--fundamentals", choices=["sec"], help="источник фундаментальных данных (США)")
    f.add_argument("--extended", action="store_true",
                   help="расширенные данные: FINRA, опционы, инсайдеры, индексы, ETF отрасли, отчёты, аналитики")
    f.add_argument("--full", action="store_true", help="все источники: --news site --macro --extended")
    f.add_argument("--macro", action="store_true",
                   help="сырьё, ставки и валюты (Yahoo) + срез Trading Economics (ARENA_TE_KEY)")
    f.add_argument("--news", choices=["site"], help="новости с сайта компании (адрес: sources.json или сайт из Yahoo)")
    f.set_defaults(func=cmd_forecast)

    s = sub.add_parser("score", help="сверить прогнозы с фактом")
    s.add_argument("--ticker")
    s.add_argument("--prices", default="yahoo")
    s.set_defaults(func=cmd_score)

    r = sub.add_parser("report", help="точность и рейтинг агентов")
    r.add_argument("--ticker")
    r.set_defaults(func=cmd_report)

    b = sub.add_parser("backtest", help="прогоны на прошлые даты")
    b.add_argument("ticker")
    b.add_argument("--start", required=True)
    b.add_argument("--end", required=True)
    b.add_argument("--every", type=int, default=5, help="каждый N-й будний день")
    b.add_argument("--dry-run", action="store_true")
    b.add_argument("--prices", default="yahoo")
    b.set_defaults(func=cmd_backtest)
    v = sub.add_parser("serve", help="запустить сайт платформы на этом компьютере")
    v.add_argument("--port", type=int, default=8000)
    v.add_argument("--prices", default="yahoo", help="yahoo или csv:/папка")
    v.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, RuntimeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
