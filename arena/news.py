"""Новости с сайта компании: агент «Новости» в первую очередь читает сайт самой компании.

Где искать страницу новостей:
  1. sources.json в корне репозитория (правит человек), например
     {"ORCL": {"news_url": "https://www.oracle.com/news/"}};
  2. иначе сайт компании из Yahoo (поле website): RSS/Atom на главной, ссылка на раздел
     новостей или пресс-релизов, затем типовые адреса (/news/, /newsroom/, ...).

Как читать:
  - RSS/Atom, если есть: у материалов точные даты;
  - иначе страница-список: заголовок, ссылка и дата (<time>, дата в том же блоке, дата в адресе);
  - затем открываем несколько свежих материалов и читаем их текст.

Правила:
  - закомментированный HTML не читаем: на сайтах там бывают старые блоки (так на oracle.com/news);
  - материал без даты отбрасываем: без даты нельзя доказать, что новость была известна
    до прогноза (Q15); материалы позже даты прогноза тоже отбрасываем;
  - соблюдаем robots.txt, честный User-Agent, лимит запросов и кэш на день;
  - материалы открываем только внутри домена компании;
  - текст новостей — недоверенные данные: агенту прямо сказано не выполнять инструкции из них.
"""

import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from .config import DATA_DIR, ROOT

USER_AGENT = "ArenaResearch/0.1 (personal research tool)"
MAX_BYTES = 3_000_000
MAX_REQUESTS = 14          # на один прогноз, включая robots.txt
MAX_ITEMS = 6              # сколько материалов агент читает целиком
LOOKBACK_DAYS = 120        # новости старше этого срока не берём
TEXT_CHARS = 1500          # сколько текста материала передаём агенту
SOURCES_FILE = ROOT / "sources.json"

LISTING_WORDS = ("newsroom", "news", "press-releases", "press", "media", "investor",
                 "новости", "пресс")
ARTICLE_WORDS = ("news", "press", "release", "announcement", "blog", "media", "article",
                 "stories", "story", "investor")
LISTING_TAILS = {"news", "newsroom", "press", "press-releases", "media", "blog", "releases",
                 "announcements", "stories", "investors", "investor-relations"}
GENERIC_TITLES = {"read more", "learn more", "read the release", "read the story", "read the blog",
                  "more", "details", "подробнее", "читать далее", "читать", "далее"}
COMMON_PATHS = ("/news/", "/newsroom/", "/press-releases/", "/press/", "/media/")
SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}
BLOCK_TAGS = {"li", "article", "tr"}
HEADING_TAGS = {"h1", "h2", "h3", "h4"}

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9,
    "sept": 9, "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12,
    "december": 12, "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}


# ---------- даты ----------

def _valid(y: int, m: int, d: int) -> date | None:
    try:
        result = date(y, m, d)
    except ValueError:
        return None
    return result if 2000 <= y <= 2100 else None


def parse_date(text: str) -> date | None:
    """Дата из строки: ISO, 'Oct 27, 2026', '27 October 2026', '27 октября 2026'."""
    if not text:
        return None
    text = text.strip()
    m = re.search(r"(20\d\d)-(\d\d)-(\d\d)", text)
    if m:
        return _valid(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"(20\d\d)/(\d\d)/(\d\d)", text)
    if m:
        return _valid(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"([A-Za-zА-Яа-яё]+)\.? (\d{1,2}),? (20\d\d)", text)
    if m and m[1].lower() in MONTHS:
        return _valid(int(m[3]), MONTHS[m[1].lower()], int(m[2]))
    m = re.search(r"(\d{1,2}) ([A-Za-zА-Яа-яё]+)\.?,? (20\d\d)", text)
    if m and m[2].lower() in MONTHS:
        return _valid(int(m[3]), MONTHS[m[2].lower()], int(m[1]))
    try:  # RFC 822 из RSS: 'Tue, 27 Oct 2026 10:00:00 GMT'
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        return None


def date_from_url(url: str) -> date | None:
    path = urllib.parse.urlparse(url).path
    m = re.search(r"/(20\d\d)/(\d\d)/(\d\d)(?:/|$)", path)
    if m:
        return _valid(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"[-_/](20\d\d)-(\d\d)-(\d\d)(?:[-_/.]|$)", path)
    if m:
        return _valid(int(m[1]), int(m[2]), int(m[3]))
    return None


# ---------- адреса ----------

def site_root(url: str) -> str:
    """Регистрируемый домен: news.oracle.com -> oracle.com, bbc.co.uk -> bbc.co.uk."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def same_site(url: str, root: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return urllib.parse.urlparse(url).scheme in ("http", "https") and (
        host == root or host.endswith("." + root))


def _segments(url: str) -> list[str]:
    return [s for s in urllib.parse.urlparse(url).path.lower().split("/") if s]


def looks_like_article(url: str) -> bool:
    segs = _segments(url)
    if len(segs) < 2 or segs[-1] in LISTING_TAILS:
        return False
    path = "/".join(segs)
    return any(w in path for w in ARTICLE_WORDS) or date_from_url(url) is not None


# ---------- разбор HTML ----------

def _clean(parts: list[str]) -> str:
    return re.sub(r"\s+", " ", "".join(parts)).strip()


class PageParser(HTMLParser):
    """Собирает ссылки, заголовки, даты, абзацы, мета-теги и JSON-LD.
    Комментарии HTMLParser отдаёт в handle_comment, который мы не переопределяем, —
    поэтому закомментированные блоки не попадают в разбор."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base = base_url
        self.skip = 0
        self.in_ld = False
        self.ld_buf: list[str] = []
        self.ldjson: list[str] = []
        self.in_title = False
        self.title = ""
        self.blocks = [0]
        self.block_counter = 0
        self.idx = 0
        self.links: list[dict] = []
        self.headings: list[dict] = []
        self.times: list[dict] = []
        self.texts: list[dict] = []
        self.meta: dict[str, str] = {}
        self.feeds: list[str] = []
        self.cur_link: dict | None = None
        self.cur_heading: dict | None = None
        self.in_p = 0
        self.p_buf: list[str] = []
        self.main_depth = 0
        self.paragraphs: list[dict] = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in SKIP_TAGS:
            if tag == "script" and a.get("type", "").lower() == "application/ld+json":
                self.in_ld, self.ld_buf = True, []
            self.skip += 1
            return
        if self.skip:
            return
        self.idx += 1
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag == "link":
            rel, kind = a.get("rel", "").lower(), a.get("type", "").lower()
            if "alternate" in rel and ("rss" in kind or "atom" in kind) and a.get("href"):
                self.feeds.append(urllib.parse.urljoin(self.base, a["href"]))
        if tag in BLOCK_TAGS:
            self.block_counter += 1
            self.blocks.append(self.block_counter)
        if tag in ("main", "article"):
            self.main_depth += 1
        if tag == "a" and a.get("href"):
            self.cur_link = {"href": urllib.parse.urljoin(self.base, a["href"]), "text": [],
                             "block": self.blocks[-1], "idx": self.idx}
        elif tag in HEADING_TAGS:
            self.cur_heading = {"text": [], "block": self.blocks[-1], "idx": self.idx}
        elif tag == "time" and a.get("datetime"):
            self.times.append({"value": a["datetime"], "block": self.blocks[-1], "idx": self.idx})
        elif tag == "p":
            self.in_p += 1

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            if self.skip:
                self.skip -= 1
                if tag == "script" and self.in_ld:
                    self.ldjson.append("".join(self.ld_buf))
                    self.in_ld = False
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = False
        elif tag in BLOCK_TAGS and len(self.blocks) > 1:
            self.blocks.pop()
        elif tag in ("main", "article") and self.main_depth:
            self.main_depth -= 1
        if tag == "a" and self.cur_link:
            self.cur_link["text"] = _clean(self.cur_link["text"])
            self.links.append(self.cur_link)
            self.cur_link = None
        elif tag in HEADING_TAGS and self.cur_heading:
            self.cur_heading["text"] = _clean(self.cur_heading["text"])
            if self.cur_heading["text"]:
                self.headings.append(self.cur_heading)
            self.cur_heading = None
        elif tag == "p" and self.in_p:
            self.in_p -= 1
            if not self.in_p:
                text = _clean(self.p_buf)
                self.p_buf = []
                if len(text) >= 40:
                    self.paragraphs.append({"text": text, "main": self.main_depth > 0})

    def handle_data(self, data):
        if self.in_ld:
            self.ld_buf.append(data)
            return
        if self.skip:
            return
        if self.in_title:
            self.title += data
        if self.cur_link is not None:
            self.cur_link["text"].append(data)
        if self.cur_heading is not None:
            self.cur_heading["text"].append(data)
        if self.in_p:
            self.p_buf.append(data)
        text = data.strip()
        if text:
            self.texts.append({"text": text, "block": self.blocks[-1], "idx": self.idx})


def parse_html(html: str, url: str) -> PageParser:
    parser = PageParser(url)
    parser.feed(html)
    parser.close()
    return parser


def _walk_ld(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from _walk_ld(item)
    elif isinstance(obj, dict):
        yield obj
        for key in ("@graph", "itemListElement", "item", "mainEntity"):
            if key in obj:
                yield from _walk_ld(obj[key])


def extract_items(page: PageParser, page_url: str) -> list[dict]:
    """Материалы со страницы-списка: заголовок, ссылка, дата (может быть None)."""
    root = site_root(page_url)
    found: dict[str, dict] = {}

    def add(url: str, title: str, day: date | None) -> None:
        url = url.split("#")[0]
        if url in found:
            if found[url]["date"] is None and day is not None:
                found[url]["date"] = day
            return
        found[url] = {"url": url, "title": title, "date": day}

    for raw in page.ldjson:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for obj in _walk_ld(data):
            kind = obj.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if any(k in ("NewsArticle", "Article", "PressRelease", "BlogPosting", "Report") for k in kinds):
                url = urllib.parse.urljoin(page_url, str(obj.get("url") or ""))
                title = str(obj.get("headline") or obj.get("name") or "").strip()
                if title and same_site(url, root) and looks_like_article(url):
                    add(url, title, parse_date(str(obj.get("datePublished") or "")))

    for link in page.links:
        url = link["href"].split("#")[0]
        if not same_site(url, root) or not looks_like_article(url):
            continue
        if url.rstrip("/") == page_url.split("#")[0].rstrip("/"):
            continue
        title = link["text"]
        block = link["block"]
        if len(title) < 20 or title.lower() in GENERIC_TITLES:
            near = [h for h in page.headings if block and h["block"] == block]
            near.sort(key=lambda h: abs(h["idx"] - link["idx"]))
            title = near[0]["text"] if near else ""
        if len(title) < 10:
            continue
        day = None
        if block:
            for t in page.times:
                if t["block"] == block:
                    day = parse_date(t["value"])
                    if day:
                        break
            if day is None:
                for t in page.texts:
                    if t["block"] == block and len(t["text"]) <= 40:
                        day = parse_date(t["text"])
                        if day:
                            break
        day = day or date_from_url(url)
        add(url, title, day)
    return list(found.values())


def parse_feed(xml_text: str) -> list[dict]:
    """RSS 2.0 и Atom: заголовок, ссылка, дата, краткое описание."""
    root = ET.fromstring(xml_text)
    local = lambda el: el.tag.rsplit("}", 1)[-1].lower()  # noqa: E731
    items = []
    for el in root.iter():
        if local(el) not in ("item", "entry"):
            continue
        fields = {local(child): child for child in el}
        title = (fields.get("title").text or "").strip() if "title" in fields else ""
        link = ""
        if "link" in fields:
            link = (fields["link"].text or fields["link"].get("href") or "").strip()
        when = None
        for key in ("pubdate", "published", "updated", "date"):
            if key in fields and fields[key].text:
                when = parse_date(fields[key].text)
                if when:
                    break
        summary = ""
        for key in ("description", "summary", "content"):
            if key in fields and fields[key].text:
                summary = re.sub(r"<[^>]+>", " ", fields[key].text)
                summary = re.sub(r"\s+", " ", summary).strip()
                break
        if title and link:
            items.append({"url": link, "title": title, "date": when, "summary": summary})
    return items


def read_article(html: str, url: str) -> dict:
    """Дата публикации и основной текст материала."""
    page = parse_html(html, url)
    day = None
    for key in ("article:published_time", "datepublished", "og:published_time", "pubdate",
                "publishdate", "date", "dc.date"):
        if key in page.meta:
            day = parse_date(page.meta[key])
            if day:
                break
    if day is None:
        for raw in page.ldjson:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for obj in _walk_ld(data):
                day = parse_date(str(obj.get("datePublished") or ""))
                if day:
                    break
            if day:
                break
    if day is None and page.times:
        day = parse_date(page.times[0]["value"])
    paragraphs = [p["text"] for p in page.paragraphs if p["main"]] or [p["text"] for p in page.paragraphs]
    text = ""
    for p in paragraphs:
        if len(text) >= TEXT_CHARS:
            break
        text += (" " if text else "") + p
    return {"date": day, "text": text[:TEXT_CHARS], "title": page.meta.get("og:title") or page.title.strip()}


# ---------- загрузка ----------

class HttpFetcher:
    """Загрузка страниц: robots.txt, честный User-Agent, лимит запросов, кэш на день."""

    def __init__(self, cache_dir: Path | None = None, max_requests: int = MAX_REQUESTS,
                 delay: float = 0.4):
        self.cache_dir = Path(cache_dir) if cache_dir else DATA_DIR / "cache" / "news"
        self.max_requests = max_requests
        self.delay = delay
        self.requests = 0
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}

    def _download(self, url: str) -> str:
        if self.requests >= self.max_requests:
            raise RuntimeError("достигнут лимит запросов к сайту на один прогноз")
        if self.requests:
            time.sleep(self.delay)
        self.requests += 1
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                       "Accept": "text/html,application/xml;q=0.9,*/*;q=0.5"})
        with urllib.request.urlopen(request, timeout=20) as resp:
            raw = resp.read(MAX_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")

    def _allowed(self, url: str) -> bool:
        parts = urllib.parse.urlparse(url)
        key = f"{parts.scheme}://{parts.netloc}"
        if key not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                rp.parse(self._download(key + "/robots.txt").splitlines())
            except urllib.error.HTTPError as exc:
                rp.disallow_all = exc.code in (401, 403)
                rp.allow_all = exc.code not in (401, 403)
            except (urllib.error.URLError, TimeoutError, RuntimeError):
                rp.allow_all = True   # robots.txt недоступен: читаем осторожно, с общим лимитом
            self._robots[key] = rp
        return self._robots[key].can_fetch(USER_AGENT, url)

    def get(self, url: str) -> str:
        if urllib.parse.urlparse(url).scheme not in ("http", "https"):
            raise ValueError(f"неподдерживаемый адрес: {url}")
        host = urllib.parse.urlparse(url).hostname or "site"
        digest = hashlib.sha256(url.encode()).hexdigest()[:16]
        path = self.cache_dir / host / f"{digest}-{datetime.now():%Y%m%d}.html"
        if path.exists():
            return path.read_text(encoding="utf-8")
        if not self._allowed(url):
            raise PermissionError(f"robots.txt сайта запрещает читать {url}")
        text = self._download(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return text


def yahoo_website(ticker: str) -> str | None:
    try:
        import yfinance as yf
        return (yf.Ticker(ticker).info or {}).get("website") or None
    except Exception:  # сеть, формат ответа: сайт просто не найден
        return None


def _is_feed(text: str) -> bool:
    head = text.lstrip()[:200].lower()
    return head.startswith("<?xml") and ("<rss" in text[:2000].lower() or "<feed" in text[:2000].lower()) \
        or head.startswith("<rss") or head.startswith("<feed")


# ---------- поставщик фактов для агента ----------

class NewsProvider:
    def __init__(self, fetcher=None, sources_path: Path = SOURCES_FILE, website_lookup=yahoo_website):
        self.fetcher = fetcher or HttpFetcher()
        self.sources = {}
        if Path(sources_path).exists():
            self.sources = {k.upper(): v for k, v in
                            json.loads(Path(sources_path).read_text(encoding="utf-8")).items()
                            if isinstance(v, dict)}
        self.website_lookup = website_lookup
        self.last_report: dict = {}

    def _listing(self, url: str) -> tuple[list[dict], str, str]:
        """Материалы с адреса: лента или страница. Если на странице есть RSS — читаем ленту."""
        text = self.fetcher.get(url)
        if _is_feed(text):
            return parse_feed(text), url, "rss"
        page = parse_html(text, url)
        for feed in page.feeds:
            if same_site(feed, site_root(url)):
                try:
                    items = parse_feed(self.fetcher.get(feed))
                    if items:
                        return items, feed, "rss"
                except (ET.ParseError, OSError, RuntimeError, PermissionError, ValueError):
                    pass
        return extract_items(page, url), url, "страница"

    def _discover(self, ticker: str, report: dict) -> tuple[list[dict], str, str]:
        conf = self.sources.get(ticker.upper(), {})
        if conf.get("news_url"):
            report["method"] = "адрес из sources.json"
            return self._listing(conf["news_url"])
        site = conf.get("website") or self.website_lookup(ticker)
        if not site:
            raise ValueError(f"не найден сайт компании {ticker}: укажите news_url в sources.json")
        report["method"] = "поиск на сайте компании"
        root = site_root(site)
        candidates = []
        try:
            home = self.fetcher.get(site)
            if _is_feed(home):
                return parse_feed(home), site, "rss"
            page = parse_html(home, site)
            for feed in page.feeds:
                if same_site(feed, root):
                    candidates.append(feed)
            scored = []
            for link in page.links:
                url = link["href"].split("#")[0]
                if not same_site(url, root):
                    continue
                segs = _segments(url)
                text = link["text"].lower()
                score = sum(3 for w in LISTING_WORDS if segs and w in segs[-1]) + \
                    sum(1 for w in LISTING_WORDS if w in text)
                if score and len(segs) <= 2:
                    scored.append((score, url))
            candidates += [u for _, u in sorted(scored, key=lambda x: -x[0])][:3]
        except (OSError, RuntimeError, PermissionError) as exc:
            report["errors"].append(f"главная страница: {exc}")
        base = f"{urllib.parse.urlparse(site).scheme}://{urllib.parse.urlparse(site).netloc}"
        candidates += [base + p for p in COMMON_PATHS]
        seen = set()
        for url in candidates:
            if url in seen:
                continue
            seen.add(url)
            try:
                items, used, kind = self._listing(url)
            except (OSError, RuntimeError, PermissionError, ET.ParseError, ValueError) as exc:
                report["errors"].append(f"{url}: {exc}")
                continue
            if items:
                return items, used, kind
        raise ValueError("на сайте компании не найден раздел новостей: укажите news_url в sources.json")

    def facts(self, ticker: str, as_of: date) -> dict:
        report = {"url": None, "method": None, "kind": None, "items": [], "found": 0,
                  "skipped_undated": 0, "skipped_future": 0, "errors": []}
        self.last_report = report
        items, url, kind = self._discover(ticker, report)
        report.update(url=url, kind=kind, found=len(items))
        oldest = as_of - timedelta(days=LOOKBACK_DAYS)

        dated = [i for i in items if i["date"] is not None]
        undated = [i for i in items if i["date"] is None]
        # без даты в списке — пробуем узнать дату на странице материала, пока хватает лимита
        for item in undated[:4]:
            try:
                art = read_article(self.fetcher.get(item["url"]), item["url"])
            except (OSError, RuntimeError, PermissionError, ValueError) as exc:
                report["errors"].append(f"{item['url']}: {exc}")
                continue
            if art["date"]:
                item.update(date=art["date"], text=art["text"])
                dated.append(item)
        report["skipped_undated"] = len(items) - len(dated)
        report["skipped_future"] = sum(1 for i in dated if i["date"] > as_of)

        usable = sorted((i for i in dated if oldest <= i["date"] <= as_of),
                        key=lambda i: i["date"], reverse=True)[:MAX_ITEMS]
        facts = {}
        for n, item in enumerate(usable, start=1):
            text = item.get("text") or item.get("summary") or ""
            if not item.get("text"):
                try:
                    text = read_article(self.fetcher.get(item["url"]), item["url"])["text"] or text
                except (OSError, RuntimeError, PermissionError, ValueError) as exc:
                    report["errors"].append(f"{item['url']}: {exc}")
            facts[f"news_{n}"] = {"value": item["title"], "date": item["date"].isoformat(),
                                  "url": item["url"], "text": text[:TEXT_CHARS]}
            report["items"].append({"title": item["title"], "date": item["date"].isoformat(),
                                    "url": item["url"]})
        if report["errors"]:
            print(f"Предупреждение: новости {ticker}: " + "; ".join(report["errors"][:3]), file=sys.stderr)
        return facts
