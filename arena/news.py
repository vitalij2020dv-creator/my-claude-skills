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
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from .config import DATA_DIR, ROOT

USER_AGENT = "ArenaResearch/0.1 (personal research tool)"
MAX_BYTES = 3_000_000
MAX_REQUESTS = 50          # на один прогноз, включая robots.txt (сайт компании + ленты)
MAX_ITEMS = 6              # сколько материалов агент читает целиком
LOOKBACK_DAYS = 120        # материалы сайта компании старше этого срока не берём
EXTRA_LOOKBACK_DAYS = 30   # сторонние новости: только последние 30 дней
MAX_TOTAL = 16             # всего материалов агенту
MAX_PER_EXTRA = 4          # не больше стольких из одного стороннего источника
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


def _ny_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")   # у Торонто тот же часовой пояс
    except Exception:  # нет базы часовых поясов: приблизительно, зимнее время
        return timezone(timedelta(hours=-5))


EXCHANGE_TZ = _ny_tz()
MARKET_OPEN = (9, 30)


def parse_datetime(text: str) -> datetime | None:
    """Момент публикации с часовым поясом (RFC 822, ISO 8601, GDELT 20261129T134500Z) или None."""
    text = (text or "").strip()
    if not text:
        return None
    m = re.match(r"^(20\d{6})T(\d{6})Z$", text)
    if m:
        return datetime.strptime(m[1] + m[2], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo is not None else None


def knowledge_date(item: dict) -> date | None:
    """С какого дня материал был известен рынку, по времени биржи (Нью-Йорк).
    Вышедшее до открытия торгов (9:30) в день D было известно до сессии D, поэтому считается днём D−1.
    Если времени нет — используем дату как есть."""
    published = item.get("published")
    if published is None:
        return item.get("date")
    local = published.astimezone(EXCHANGE_TZ)
    day = local.date()
    if (local.hour, local.minute) < MARKET_OPEN:
        day -= timedelta(days=1)
    return day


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
        when, published = None, None
        for key in ("pubdate", "published", "updated", "date"):
            if key in fields and fields[key].text:
                when = parse_date(fields[key].text)
                published = parse_datetime(fields[key].text)
                if when:
                    break
        summary = ""
        for key in ("full-text", "description", "summary", "content"):
            if key in fields and fields[key].text:
                summary = re.sub(r"<[^>]+>", " ", fields[key].text)
                summary = re.sub(r"\s+", " ", summary).strip()
                break
        publisher = (fields["source"].text or "").strip() if "source" in fields else ""
        if title and link:
            items.append({"url": link, "title": title, "date": when, "summary": summary,
                          "publisher": publisher, "published": published})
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
        self.delay = min(delay, 0.25)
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

# ---------- сторонние бесплатные источники ----------

SOURCE_LABELS = {"site": "сайт компании", "sec": "SEC 8-K", "yahoo": "Yahoo Finance",
                 "google": "Google News", "gdelt": "GDELT", "rbc": "РБК", "seekingalpha": "Seeking Alpha",
                 "bing": "Bing News", "yahoo_rss": "Yahoo Finance RSS", "nasdaq": "Nasdaq",
                 "business_rss": "деловые ленты"}
# Google News и Yahoo RSS не включены: их robots.txt запрещает автоматическое чтение этих лент
# (проверено на живом запуске). Код оставлен для явного включения, если правила изменятся.
EXTRA_SOURCES = ("sec", "yahoo", "nasdaq", "seekingalpha", "bing", "gdelt", "business_rss", "rbc")
YAHOO_RSS = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region={region}&lang=en-{region}"
NASDAQ_RSS = "https://www.nasdaq.com/feed/rssoutbound?symbol={symbol}"
# Общие деловые ленты: берём только материалы, где упомянута компания
BUSINESS_FEEDS = {
    "CNBC": "https://www.cnbc.com/id/10001147/device/rss/rss.html",
    "Investing.com": "https://www.investing.com/rss/news.rss",
    "PR Newswire": "https://www.prnewswire.com/rss/news-releases-list.rss",
    "The Globe and Mail": "https://www.theglobeandmail.com/arc/outboundfeeds/rss/category/business/",
    "Seeking Alpha · новости рынка": "https://seekingalpha.com/market_currents.xml",
}


class NotApplicable(Exception):
    """Источник не подходит для этой бумаги (например, только для США)."""


class RateLimited(Exception):
    """Источник ограничил частоту запросов (HTTP 429)."""
BING_RSS = "https://www.bing.com/news/search?q={q}&format=rss&setlang=en&cc={cc}"
SEEKING_ALPHA_RSS = "https://seekingalpha.com/api/sa/combined/{symbol}.xml"
RBC_RSS = "https://rssexport.rbc.ru/rbcnews/news/30/full.rss"
RBC_RSS_LONG = "https://rssexport.rbc.ru/rbcnews/news/100/full.rss"   # если отдаётся — больше материалов
SEC_ITEMS = {
    "1.01": "заключение существенного договора", "1.02": "расторжение существенного договора",
    "1.03": "банкротство", "2.01": "покупка или продажа активов",
    "2.02": "результаты деятельности (отчётность)", "2.03": "новые долговые обязательства",
    "2.04": "ускоренное погашение долга", "2.05": "расходы на реструктуризацию",
    "2.06": "обесценение активов", "3.01": "угроза делистинга", "3.02": "продажа акций без регистрации",
    "4.01": "смена аудитора", "4.02": "недостоверность прежней отчётности",
    "5.01": "смена контроля", "5.02": "изменения в руководстве или совете директоров",
    "5.03": "изменения устава", "5.07": "итоги голосования акционеров",
    "7.01": "раскрытие информации (Reg FD)", "8.01": "прочие существенные события",
}
CORP_SUFFIX = re.compile(r"[,.]?\s+(corporation|corp|incorporated|inc|ltd|limited|plc|co|company|holdings|group)\.?$", re.I)


def clean_company_name(name: str) -> str:
    name = (name or "").strip()
    for _ in range(2):
        name = CORP_SUFFIX.sub("", name).strip()
    return name


def yahoo_company_name(ticker: str) -> str | None:
    try:
        import yfinance as yf
        info = yf.Ticker(ticker).info or {}
        return info.get("shortName") or info.get("longName")
    except Exception:
        return None


def yahoo_news(ticker: str) -> list:
    import yfinance as yf
    return yf.Ticker(ticker).news or []


def _title_key(title: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", title.lower())[:60]


def items_from_yahoo(raw: list) -> list[dict]:
    """Новости yfinance: новый формат ({'content': {...}}) и старый (плоский словарь)."""
    out = []
    for entry in raw:
        c = entry.get("content") if isinstance(entry.get("content"), dict) else entry
        title = str(c.get("title") or "").strip()
        url = ((c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url")
               or c.get("link") or "")
        raw_time = str(c.get("pubDate") or c.get("displayTime") or "")
        when, published = parse_date(raw_time), parse_datetime(raw_time)
        if when is None and isinstance(c.get("providerPublishTime"), (int, float)):
            published = datetime.fromtimestamp(c["providerPublishTime"], timezone.utc)
            when = published.date()
        publisher = (c.get("provider") or {}).get("displayName") or c.get("publisher") or ""
        if title and url:
            out.append({"title": title, "url": url, "date": when, "summary": str(c.get("summary") or ""),
                        "published": published,
                        "source": "Yahoo Finance" + (f" · {publisher}" if publisher else "")})
    return out


def items_from_google(feed_items: list[dict]) -> list[dict]:
    out = []
    for i in feed_items:
        title, publisher = i["title"], i.get("publisher", "")
        if publisher and title.endswith(" - " + publisher):
            title = title[: -len(publisher) - 3].strip()
        elif not publisher and " - " in title:
            title, publisher = title.rsplit(" - ", 1)
        out.append({"title": title, "url": i["url"], "date": i["date"], "summary": "",
                    "published": i.get("published"),
                    "source": "Google News" + (f" · {publisher}" if publisher else "")})
    return out


def items_from_gdelt(data: dict) -> list[dict]:
    out = []
    for a in data.get("articles", []) or []:
        seen = str(a.get("seendate") or "")
        when = _valid(int(seen[:4]), int(seen[4:6]), int(seen[6:8])) if re.match(r"^20\d{6}", seen) else None
        if a.get("title") and a.get("url"):
            out.append({"title": a["title"].strip(), "url": a["url"], "date": when, "summary": "",
                        "published": parse_datetime(seen),
                        "source": "GDELT" + (f" · {a['domain']}" if a.get("domain") else "")})
    return out


def seeking_alpha_symbol(ticker: str) -> str:
    """ORCL -> ORCL; SHOP.TO -> SHOP:CA (обозначение канадских бумаг на Seeking Alpha)."""
    base, _, suffix = ticker.upper().partition(".")
    return f"{base}:CA" if suffix in ("TO", "V", "CN", "NE") else base


def items_from_bing(feed_items: list[dict]) -> list[dict]:
    """Bing отдаёт ссылки через свой переход (apiclick.aspx?...&url=...): достаём настоящий адрес."""
    out = []
    for i in feed_items:
        url = i["url"]
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if "apiclick" in url and query.get("url"):
            url = query["url"][0]
        publisher = i.get("publisher", "")
        out.append({"title": i["title"], "url": url, "date": i["date"], "summary": i.get("summary", "")[:400],
                    "published": i.get("published"),
                    "source": "Bing News" + (f" · {publisher}" if publisher else "")})
    return out


def items_from_seeking_alpha(feed_items: list[dict]) -> list[dict]:
    return [{"title": i["title"], "url": i["url"], "date": i["date"], "summary": i.get("summary", "")[:400],
             "published": i.get("published"), "source": "Seeking Alpha"} for i in feed_items]


def filter_by_names(feed_items: list[dict], names: list[str], source: str) -> list[dict]:
    """Общая лента: оставляем только материалы, где компания упомянута отдельным словом."""
    patterns = [re.compile(r"(?<![0-9A-Za-zА-Яа-яЁё])" + re.escape(n) + r"(?![0-9A-Za-zА-Яа-яЁё])", re.I)
                for n in names if n and len(n) >= 3]
    out = []
    for i in feed_items:
        haystack = f"{i['title']} {i.get('summary', '')}"
        if any(p.search(haystack) for p in patterns):
            out.append({"title": i["title"], "url": i["url"], "date": i["date"],
                        "summary": i.get("summary", "")[:TEXT_CHARS], "source": source,
                        "published": i.get("published")})
    return out


def mentions(item: dict, names: list[str]) -> bool:
    """Упомянута ли компания отдельным словом в заголовке или описании."""
    haystack = f"{item['title']} {item.get('summary', '')}"
    return any(re.search(r"(?<![0-9A-Za-zА-Яа-яЁё])" + re.escape(n) + r"(?![0-9A-Za-zА-Яа-яЁё])", haystack, re.I)
               for n in names if n and len(n) >= 3)


def items_from_rbc_rss(feed_items: list[dict], names: list[str]) -> list[dict]:
    """Общая лента РБК: оставляем только материалы, где упомянута компания."""
    return filter_by_names(feed_items, names, "РБК · лента")


def items_from_feed(feed_items: list[dict], source: str) -> list[dict]:
    """Лента по тикеру (Yahoo RSS, Nasdaq): всё про бумагу, фильтр не нужен."""
    return [{"title": i["title"], "url": i["url"], "date": i["date"], "summary": i.get("summary", "")[:400],
             "published": i.get("published"),
             "source": source + (f" · {i['publisher']}" if i.get("publisher") else "")} for i in feed_items]


def items_from_sec(data: dict, cik: str) -> list[dict]:
    recent = data.get("filings", {}).get("recent", {})
    out = []
    for i, form in enumerate(recent.get("form", [])):
        if form not in ("8-K", "8-K/A"):
            continue
        filed = parse_date(recent["filingDate"][i])
        codes = [c.strip() for c in str((recent.get("items") or [""] * (i + 1))[i]).split(",") if c.strip()]
        meaning = "; ".join(SEC_ITEMS.get(c, f"пункт {c}") for c in codes if c != "9.01") or "существенное событие"
        accession = recent["accessionNumber"][i].replace("-", "")
        url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession}/"
               f"{recent.get('primaryDocument', [''] * (i + 1))[i]}")
        out.append({"title": f"Форма {form}: {meaning}", "url": url, "date": filed, "summary": "",
                    "source": "SEC 8-K"})
    return out


# ---------- поставщик фактов для агента ----------

class NewsProvider:
    """Сначала сайт компании (читается целиком), затем бесплатные сторонние источники
    (заголовки и краткие описания). Сбой одного источника не мешает остальным."""

    def __init__(self, fetcher=None, sources_path: Path = SOURCES_FILE, website_lookup=yahoo_website,
                 extra=EXTRA_SOURCES, name_lookup=yahoo_company_name, yahoo=yahoo_news, sec_client=None):
        self.fetcher = fetcher or HttpFetcher()
        self.sources = {}
        if Path(sources_path).exists():
            self.sources = {k.upper(): v for k, v in
                            json.loads(Path(sources_path).read_text(encoding="utf-8")).items()
                            if isinstance(v, dict)}
        self.website_lookup = website_lookup
        self.extra = tuple(extra)
        self.name_lookup = name_lookup
        self.yahoo = yahoo
        self.sec_client = sec_client
        self.last_report: dict = {}

    # --- сайт компании ---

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

    def _site_items(self, ticker: str, as_of: date, report: dict) -> list[dict]:
        items, url, kind = self._discover(ticker, report)
        report.update(url=url, kind=kind, found=len(items))
        oldest = as_of - timedelta(days=LOOKBACK_DAYS)
        dated = [i for i in items if i["date"] is not None]
        for item in [i for i in items if i["date"] is None][:4]:   # дата только на странице материала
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
        for item in usable:
            if not item.get("text"):
                try:
                    item["text"] = read_article(self.fetcher.get(item["url"]), item["url"])["text"]
                except (OSError, RuntimeError, PermissionError, ValueError) as exc:
                    report["errors"].append(f"{item['url']}: {exc}")
                    item["text"] = item.get("summary", "")
            item["source"] = "сайт компании"
        return usable

    # --- сторонние источники ---

    def company_name(self, ticker: str) -> str:
        conf = self.sources.get(ticker.upper(), {})
        name = conf.get("name") or (self.name_lookup(ticker) if self.name_lookup else None) or ""
        return clean_company_name(name) or ticker.split(".")[0].upper()

    def _get_with_retry(self, url: str) -> str:
        """GDELT разрешает примерно один запрос в 5 секунд: на 429 ждём и пробуем ещё раз."""
        try:
            return self.fetcher.get(url)
        except urllib.error.HTTPError as exc:
            if exc.code != 429:
                raise
        time.sleep(10)
        try:
            return self.fetcher.get(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise RateLimited("источник ограничивает частоту запросов; попробуйте позже "
                                  "(удачный ответ кэшируется на день)") from exc
            raise

    def _extra_items(self, key: str, ticker: str, name: str, as_of: date) -> list[dict]:
        if key == "yahoo":
            return items_from_yahoo(self.yahoo(ticker))
        if key == "google":
            canada = ticker.upper().endswith((".TO", ".V", ".CN", ".NE"))
            hl, gl, ceid = ("en-CA", "CA", "CA:en") if canada else ("en-US", "US", "US:en")
            q = urllib.parse.quote(f'"{name}" stock')
            url = f"https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"
            return items_from_google(parse_feed(self.fetcher.get(url)))
        if key == "gdelt":
            start = (as_of - timedelta(days=EXTRA_LOOKBACK_DAYS)).strftime("%Y%m%d000000")
            end = as_of.strftime("%Y%m%d235959")
            q = urllib.parse.quote(f'"{name}" (stock OR shares OR earnings) sourcelang:english')
            url = ("https://api.gdeltproject.org/api/v2/doc/doc?mode=artlist&format=json&maxrecords=50"
                   f"&sort=datedesc&query={q}&startdatetime={start}&enddatetime={end}")
            items = items_from_gdelt(json.loads(self._get_with_retry(url)))
            # GDELT находит слово где-то в тексте статьи, а агент видит только заголовок
            relevant = [i for i in items if mentions(i, [name, ticker.split(".")[0]])]
            self._diag[key] = f"получено {len(items)}, без компании в заголовке отброшено {len(items) - len(relevant)}"
            return relevant
        if key == "yahoo_rss":
            canada = ticker.upper().endswith((".TO", ".V", ".CN", ".NE"))
            url = YAHOO_RSS.format(symbol=urllib.parse.quote(ticker), region="CA" if canada else "US")
            return items_from_feed(parse_feed(self.fetcher.get(url)), "Yahoo Finance RSS")
        if key == "nasdaq":
            if "." in ticker:
                raise NotApplicable("лента Nasdaq — только для бумаг США")
            items = items_from_feed(parse_feed(self.fetcher.get(NASDAQ_RSS.format(symbol=ticker))), "Nasdaq")
            relevant = [i for i in items if mentions(i, [name, ticker])]   # в ленте бывают общие новости рынка
            self._diag[key] = f"получено {len(items)}, не про компанию отброшено {len(items) - len(relevant)}"
            return relevant
        if key == "business_rss":
            conf = self.sources.get(ticker.upper(), {})
            names = [name, conf.get("name_ru")]
            found, failed, scanned = [], [], 0
            for label, url in BUSINESS_FEEDS.items():
                try:
                    feed = parse_feed(self.fetcher.get(url))
                    scanned += len(feed)
                    found += filter_by_names(feed, names, label)
                except Exception as exc:  # одна лента не ответила — читаем остальные
                    failed.append(f"{label}: {exc}")
            self._diag[key] = (f"ответили {len(BUSINESS_FEEDS) - len(failed)} из {len(BUSINESS_FEEDS)}, "
                               f"просмотрено {scanned}, про компанию {len(found)}")
            if failed:
                self.last_report.setdefault("errors", []).extend(failed[:3])
            if len(failed) == len(BUSINESS_FEEDS):
                raise OSError("ни одна деловая лента не ответила")
            return found
        if key == "bing":
            canada = ticker.upper().endswith((".TO", ".V", ".CN", ".NE"))
            url = BING_RSS.format(q=urllib.parse.quote(f'"{name}" stock'), cc="ca" if canada else "us")
            return items_from_bing(parse_feed(self.fetcher.get(url)))
        if key == "seekingalpha":
            url = SEEKING_ALPHA_RSS.format(symbol=urllib.parse.quote(seeking_alpha_symbol(ticker), safe=":"))
            return items_from_seeking_alpha(parse_feed(self.fetcher.get(url)))
        if key == "rbc":
            # поиск РБК не используем: его robots.txt запрещает автоматические запросы (живой запуск)
            conf = self.sources.get(ticker.upper(), {})
            name_ru = conf.get("name_ru") or name
            names = [name_ru, name, ticker.split(".")[0].upper()]
            try:
                feed = parse_feed(self.fetcher.get(RBC_RSS_LONG))
            except (OSError, RuntimeError, PermissionError, ValueError, ET.ParseError):
                feed = parse_feed(self.fetcher.get(RBC_RSS))
            found = items_from_rbc_rss(feed, names)
            self._diag[key] = f"общая лента: просмотрено {len(feed)}, про компанию {len(found)}"
            return found
        if key == "sec":
            if self.sec_client is None:
                from .fundamentals import EdgarClient
                self.sec_client = EdgarClient()      # без ARENA_SEC_USER_AGENT — RuntimeError
            cik = self.sec_client.cik(ticker)
            return items_from_sec(self.sec_client.submissions(ticker), cik)
        raise ValueError(f"неизвестный источник {key}")

    # --- сборка ---

    def facts(self, ticker: str, as_of: date) -> dict:
        report = {"url": None, "method": None, "kind": None, "items": [], "found": 0,
                  "skipped_undated": 0, "skipped_future": 0, "errors": [], "by_source": {}}
        self.last_report = report
        self._diag = {}
        try:
            site = self._site_items(ticker, as_of, report)
            report["by_source"]["site"] = {"label": SOURCE_LABELS["site"], "status": "ok", "count": len(site),
                                           "used": len(site)}
        except Exception as exc:  # сайт недоступен: остальные источники всё равно пробуем
            site = []
            report["errors"].append(f"сайт компании: {exc}")
            report["by_source"]["site"] = {"label": SOURCE_LABELS["site"], "status": "ошибка", "count": 0,
                                           "error": str(exc)}

        name = self.company_name(ticker) if self.extra else ticker
        oldest = as_of - timedelta(days=EXTRA_LOOKBACK_DAYS)
        extra: list[dict] = []
        for key in self.extra:
            entry = {"label": SOURCE_LABELS.get(key, key), "status": "ok", "count": 0}
            try:
                items = self._extra_items(key, ticker, name, as_of)
                for i in items:
                    i["date"] = knowledge_date(i)
                fresh = [i for i in items if i["date"] and oldest <= i["date"] <= as_of]
                late = sorted(i["date"] for i in items if i["date"] and i["date"] > as_of)
                for i in fresh:
                    i["_key"] = key
                entry.update(count=len(fresh), received=len(items), used=0,
                             future=len(late))
                if late:
                    entry["future_range"] = f"{late[0]}…{late[-1]}" if late[0] != late[-1] else str(late[0])
                if self._diag.get(key):
                    entry["note"] = self._diag[key]
                extra += fresh
            except NotApplicable as exc:
                entry.update(status="не применимо", error=str(exc))
            except RateLimited as exc:
                entry.update(status="лимит", error=str(exc))
            except Exception as exc:
                missing = "ARENA_SEC_USER_AGENT" in str(exc)
                entry.update(status="не настроен" if missing else "ошибка", error=str(exc))
                if not missing:
                    report["errors"].append(f"{entry['label']}: {exc}")
            report["by_source"][key] = entry

        # сайт компании первым, затем сторонние по свежести; без дублей, с лимитами
        chosen, seen_titles, seen_urls, per_source = [], set(), set(), {}
        for item in site:
            chosen.append(item)
            seen_titles.add(_title_key(item["title"]))
            seen_urls.add(item["url"])
        for item in sorted(extra, key=lambda i: i["date"], reverse=True):
            if len(chosen) >= MAX_TOTAL:
                break
            base = item["source"].split(" · ")[0]
            key = _title_key(item["title"])
            if key in seen_titles or item["url"] in seen_urls or per_source.get(base, 0) >= MAX_PER_EXTRA:
                continue
            per_source[base] = per_source.get(base, 0) + 1
            seen_titles.add(key)
            seen_urls.add(item["url"])
            chosen.append(item)
            report["by_source"][item["_key"]]["used"] += 1

        facts = {}
        for n, item in enumerate(chosen, start=1):
            published = item.get("published")
            stamp = published.astimezone(EXCHANGE_TZ).strftime("%Y-%m-%d %H:%M ET") if published else None
            facts[f"news_{n}"] = {"value": item["title"], "date": item["date"].isoformat(),
                                  "url": item["url"], "source": item["source"],
                                  "text": (item.get("text") or item.get("summary") or "")[:TEXT_CHARS]}
            if stamp:
                facts[f"news_{n}"]["published"] = stamp
            report["items"].append({"title": item["title"], "date": item["date"].isoformat(),
                                    "url": item["url"], "source": item["source"], "published": stamp})
        if report["errors"]:
            print(f"Предупреждение: новости {ticker}: " + "; ".join(report["errors"][:3]), file=sys.stderr)
        return facts
