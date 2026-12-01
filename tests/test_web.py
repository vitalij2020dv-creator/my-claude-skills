"""Тесты сайта: API, проверки безопасности и ошибки ввода."""

import http.client
import json
import sys
import threading
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from arena.journal import Journal  # noqa: E402
from arena.web import create_server  # noqa: E402
from test_arena import _next_weekday, _write_prices  # noqa: E402


@pytest.fixture()
def site(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    folder = tmp_path / "prices"
    for ticker, base in [("ABC", 100.0), ("^IXIC", 18000.0), ("^GSPTSE", 24000.0)]:
        _write_prices(folder, ticker, date(2026, 1, 1), days=200, base=base)
    last = date.fromisoformat(
        (folder / "ABC.csv").read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0])
    server = create_server(0, f"csv:{folder}", Journal(tmp_path / "data"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {"port": server.server_address[1], "target": _next_weekday(last), "folder": folder}
    server.shutdown()
    server.server_close()


def call(site, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", site["port"], timeout=10)
    hdrs = dict(headers or {})
    if host:
        hdrs["Host"] = host
    payload = None
    if body is not None:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    conn.request(method, path, body=payload, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


JSON = {"Content-Type": "application/json"}


def test_home_page_is_served(site):
    status, data = call(site, "GET", "/")
    assert status == 200 and "Арена агентов".encode() in data


def test_forecast_roundtrip_and_report(site):
    body = {"ticker": "abc", "date": site["target"].isoformat(), "dry_run": True}
    status, data = call(site, "POST", "/api/forecast", body, JSON)
    record = json.loads(data)
    assert status == 200 and record["ticker"] == "ABC"
    assert record["verdict"]["label"] == "неполный"

    status, data = call(site, "GET", "/api/records")
    assert status == 200 and len(json.loads(data)) == 1

    status, data = call(site, "GET", f"/api/record?ticker=ABC&date={site['target'].isoformat()}")
    assert status == 200 and json.loads(data)["agents"]["technical"]["included"]

    status, data = call(site, "GET", "/api/report")
    assert status == 200 and json.loads(data)["total"] == 1


def test_bad_input_gets_clear_error(site):
    for body in ({"ticker": "AB C!", "date": "2026-10-08"},
                 {"ticker": "ABC", "date": "не дата"}):
        status, data = call(site, "POST", "/api/forecast", body, JSON)
        assert status == 400 and json.loads(data)["error"]


def test_real_run_without_key_is_refused_with_explanation(site):
    body = {"ticker": "ABC", "date": site["target"].isoformat(), "dry_run": False}
    status, data = call(site, "POST", "/api/forecast", body, JSON)
    assert status == 400 and "ANTHROPIC_API_KEY" in json.loads(data)["error"]


def test_foreign_host_header_is_rejected(site):
    assert call(site, "GET", "/", host="evil.example")[0] == 403
    assert call(site, "POST", "/api/forecast", {}, JSON, host="evil.example")[0] == 403


def test_post_without_json_content_type_is_rejected(site):
    status, _ = call(site, "POST", "/api/forecast", b"ticker=ABC",
                     {"Content-Type": "application/x-www-form-urlencoded"})
    assert status == 415


def test_oversized_body_is_rejected(site):
    status, _ = call(site, "POST", "/api/forecast", b"x" * 20_000, JSON)
    assert status == 413
