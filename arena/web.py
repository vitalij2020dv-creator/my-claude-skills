"""Локальный сайт платформы: python run.py serve

Безопасность: сервер слушает только 127.0.0.1. Он может тратить деньги на вызовы API,
поэтому доступен только с вашего компьютера. Дополнительно:
  - проверяется заголовок Host (защита от DNS-rebinding);
  - POST принимается только с Content-Type: application/json (сторонний сайт не может
    отправить такой запрос из формы);
  - ошибки сервера не раскрывают внутренности клиенту.
"""

import json
import os
import re
import sys
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import forecast as fc
from . import stats
from .config import ACCURACY_THRESHOLD, AGENTS, DATA_DIR, MODEL
from .data import make_source
from .journal import Journal

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
TICKER = re.compile(r"^[A-Za-z0-9.^\-]{1,12}$")
MAX_BODY = 10_000


class App:
    def __init__(self, journal: Journal, prices: str):
        self.journal = journal
        self.prices = prices
        self.allowed_hosts: set[str] = set()


def _summary(record: dict) -> dict:
    outcome = record.get("outcome")
    return {
        "ticker": record["ticker"],
        "target_date": record["target_date"],
        "horizon": record["horizon"],
        "label": record["verdict"]["label"],
        "low": record["verdict"]["low"],
        "high": record["verdict"]["high"],
        "dry_run": record.get("dry_run", False),
        "needs_review": record.get("needs_review", False),
        "outcome": None if not outcome else {
            "close": outcome["close"], "day_low": outcome.get("day_low"),
            "day_high": outcome.get("day_high"), "hit_verdict": outcome["hit_verdict"],
            "hit_baseline": outcome["hit_baseline"]},
    }


def report_data(records: list[dict]) -> dict:
    ratings = []
    for name in AGENTS:
        for horizon in range(1, 6):
            rating = stats.agent_rating(records, name, horizon)
            if rating["n"]:
                ratings.append(rating)
    debate = [c for c in (stats.debate_credit(records, name) for name in AGENTS) if c["n"]]
    return {
        "total": len(records),
        "scored": sum(1 for r in records if r.get("outcome")),
        "needs_review": sum(1 for r in records if r.get("needs_review")),
        "threshold": ACCURACY_THRESHOLD,
        "ratings": ratings,
        "debate": debate,
    }


def _make_client():
    import anthropic
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("не задан ANTHROPIC_API_KEY: включите «без модели» или задайте ключ "
                           "перед запуском сайта")
    return anthropic.Anthropic()


def do_forecast(app: App, body: dict) -> dict:
    ticker = str(body.get("ticker", "")).strip()
    if not TICKER.match(ticker):
        raise ValueError("тикер: латинские буквы, цифры, точка, до 12 символов (например ORCL)")
    try:
        target = date.fromisoformat(str(body.get("date", "")))
    except ValueError:
        raise ValueError("дата должна быть в формате ГГГГ-ММ-ДД") from None
    dry_run = bool(body.get("dry_run", True))
    fundamentals = None
    if body.get("fundamentals"):
        from .fundamentals import EdgarClient
        fundamentals = EdgarClient()
    news = None
    if body.get("news"):
        from .news import NewsProvider
        news = NewsProvider()
    macro = None
    if body.get("macro"):
        from .macro import MacroProvider
        macro = MacroProvider()
    extended = {}
    if body.get("extended"):
        from .cli import _extended
        extended = _extended(True)
    client = None if dry_run else _make_client()
    return fc.run_forecast(ticker, target, make_source(app.prices), app.journal,
                           client=client, dry_run=dry_run, fundamentals=fundamentals, news=news,
                           macro=macro, **extended)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # тихий режим: без построчных логов запросов
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            return self.headers.get("Host") in app.allowed_hosts

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "неверный Host"})
            url = urlparse(self.path)
            query = parse_qs(url.query)
            ticker = (query.get("ticker", [None])[0] or "").upper() or None
            if url.path == "/":
                page = (WEB_DIR / "index.html").read_bytes()
                return self._send(200, page, "text/html; charset=utf-8")
            if url.path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if url.path == "/api/config":
                return self._json(200, {
                    "agents": AGENTS, "threshold": ACCURACY_THRESHOLD, "model": MODEL,
                    "has_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
                    "sec_ready": bool(os.environ.get("ARENA_SEC_USER_AGENT")),
                    "te_key": bool(os.environ.get("ARENA_TE_KEY")),
                    "prices": app.prices})
            if url.path == "/api/report":
                return self._json(200, report_data(app.journal.records(ticker)))
            if url.path == "/api/records":
                records = app.journal.records(ticker)
                return self._json(200, [_summary(r) for r in reversed(records)][:200])
            if url.path == "/api/record":
                try:
                    day = date.fromisoformat(query.get("date", [""])[0])
                except ValueError:
                    return self._json(400, {"error": "нужна дата ГГГГ-ММ-ДД"})
                record = app.journal.get(ticker or "", day) if ticker else None
                return self._json(200, record) if record else self._json(404, {"error": "не найдено"})
            return self._json(404, {"error": "не найдено"})

        def do_POST(self):
            if not self._host_ok():
                return self._json(403, {"error": "неверный Host"})
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json(415, {"error": "нужен Content-Type: application/json"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._json(400, {"error": "неверная длина запроса"})
            if length > MAX_BODY:
                return self._json(413, {"error": "запрос слишком большой"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json(400, {"error": "тело запроса не JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "ожидался JSON-объект"})

            path = urlparse(self.path).path
            try:
                if path == "/api/forecast":
                    return self._json(200, do_forecast(app, body))
                if path == "/api/score":
                    ticker = str(body.get("ticker") or "").upper() or None
                    updated = fc.score_pending(app.journal, make_source(app.prices), ticker)
                    return self._json(200, {"updated": updated})
            except (ValueError, RuntimeError) as exc:
                return self._json(400, {"error": str(exc)})
            except Exception as exc:  # неожиданное: подробности только в консоли сервера
                print(f"Ошибка сервера: {type(exc).__name__}: {exc}", file=sys.stderr)
                return self._json(500, {"error": "внутренняя ошибка, подробности в консоли сервера"})
            return self._json(404, {"error": "не найдено"})

    return Handler


def create_server(port: int = 8000, prices: str = "yahoo",
                  journal: Journal | None = None) -> ThreadingHTTPServer:
    app = App(journal or Journal(DATA_DIR), prices)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    actual = server.server_address[1]
    app.allowed_hosts = {f"127.0.0.1:{actual}", f"localhost:{actual}"}
    return server


def serve(port: int = 8000, prices: str = "yahoo") -> None:
    server = create_server(port, prices)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Сайт платформы: {url}   (остановить: Ctrl+C)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
    finally:
        server.server_close()
