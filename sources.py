"""Direct, fixed-host subscriptions and Tavily discovery. Never fetch search-result URLs."""

import asyncio
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
from bs4 import BeautifulSoup

from .settings import BJ, NewsError, tavily_keys

ARXIV = "https://rss.arxiv.org/rss/math"
PKU = "https://math.pku.edu.cn/kxyj/xzky/index.htm"
MIS = "https://www.mis.mpg.de/events/"
QUERIES = {
    "Tavily 英文": "AI for mathematics new mathematical discovery open problem conjecture proof counterexample research mathematicians",
    "Tavily 中文": "AI 辅助数学研究 解决数学开放问题 发现猜想 证明 反例 数学家 最新论文",
    "Tavily 学术": '"AI for Mathematics" research program workshop conference AI4Math calls mathematical discovery',
}
SIGNALS = re.compile(
    r"\b(?:ai|llms?|gpt\w*|lean4?|leanprover|alphaproof|alphageometry|alphaevolve|"
    r"funsearch|deepseek\w*|chatgpt|gemini|claude|isabelle|coq|rocq|mathlib|reinforcement learning|"
    r"machine[- ]learning|deep learning|language models?|neural|artificial intelligence|"
    r"automated (?:reasoning|conjectur\w*|theorem proving|proof\w*)|symbolic regression|"
    r"formali[zs](?:e\w*|ation\w*|ing)|computer[- ]assisted|foundation models?)\b|ai4math|"
    r"数学大模型|人工智能|机器学习|深度学习|神经网络|自动定理|形式化|大语言模型|AI(?=[\u4e00-\u9fff])",
    re.IGNORECASE,
)
PAPER = re.compile(r"/(?:abs|pdf)/([0-9]{4}\.[0-9]{4,5})(?:v\d+)?(?:\.pdf)?/?")
MAX_BYTES = 12 * 1024**2
SOURCE_ERRORS = (
    NewsError,
    aiohttp.ClientError,
    OSError,
    ValueError,
    ET.ParseError,
    OverflowError,
)


@dataclass(frozen=True)
class Item:
    source: str
    url: str
    title: str
    text: str
    date_hint: str = ""


def compact(value: str) -> str:
    return " ".join(value.split())


def clean_url(raw: str) -> str:
    if (
        not isinstance(raw, str)
        or len(raw) > 450
        or re.search(r"[\s\x00-\x1f\\\[\]<>]", raw)
    ):
        return ""
    try:
        u = urlsplit(raw)
        host = u.hostname or ""
        if (
            u.scheme not in ("https", "http")
            or u.username is not None
            or u.port is not None
            or "." not in host
            or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host)
            or host.endswith((".local", ".localhost", ".internal"))
        ):
            return ""
        if host in ("www.arxiv.org", "arxiv.org", "export.arxiv.org") and (
            m := PAPER.fullmatch(u.path)
        ):
            return f"https://arxiv.org/abs/{m[1]}"
        query = [
            (k, v)
            for k, v in parse_qsl(u.query, keep_blank_values=True)
            if not k.lower().startswith(("utm_", "fbclid", "gclid"))
        ]
        return urlunsplit((u.scheme, host, u.path or "/", urlencode(query), ""))
    except ValueError:
        return ""


def parse_arxiv(data: bytes, today: date) -> list[Item]:
    if b"<!DOCTYPE" in data.upper():
        raise NewsError("订阅内容异常")
    channel = ET.fromstring(data).find("channel")
    if channel is None or not channel.findtext("title"):
        raise NewsError("未识别 arXiv 订阅")
    results = []
    for row in channel.findall("item"):
        title = compact(row.findtext("title", ""))
        abstract = compact(row.findtext("description", ""))
        if not SIGNALS.search(title + " " + abstract):
            continue
        url = clean_url(row.findtext("link", "").strip())
        if (
            not PAPER.fullmatch(urlsplit(url).path)
            or not url.startswith("https://arxiv.org/abs/")
            or not title
            or not abstract
        ):
            continue
        stamp = row.findtext("pubDate") or channel.findtext("pubDate")
        if not stamp:
            raise NewsError("论文订阅缺少日期")
        day = parsedate_to_datetime(stamp).astimezone(BJ).date()
        if not today - timedelta(days=7) <= day <= today + timedelta(days=1):
            continue
        authors = ", ".join(x.text or "" for x in row.findall("{*}creator"))
        results.append(
            Item(
                "arXiv",
                url,
                title[:300],
                f"{authors[:200]} {abstract[:2200]}",
                day.isoformat(),
            )
        )
    return results


def meetings(data: bytes, base: str, today: date) -> list[Item]:
    soup = BeautifulSoup(data.decode("utf-8"), "html.parser")
    pku = base == PKU
    links = soup.select(
        ".subAcademic_info a[href]"
        if pku
        else 'h3 a[href^="/events/series/"], h3 a[href^="/events/event/"]'
    )
    if not links:
        raise NewsError("未找到会议目录，请检查页面结构")
    result = {}
    for link in links:
        title = compact(
            (link.select_one(".show-on-desktop") or link).get_text(" ", strip=True)
        )
        if not SIGNALS.search(title):
            continue
        url = clean_url(urljoin(base, link["href"]))
        if (
            not url
            or urlsplit(url).netloc != urlsplit(base).netloc
            or not url.startswith("https://")
        ):
            continue
        if pku:
            row = link.find_parent("li")
            stamp = row.select_one(".dateLeft") if row else None
            day = (
                datetime.strptime(stamp.get_text(" ", strip=True), "%d %Y.%m").date()
                if stamp
                else None
            )
        else:
            text = link.parent.parent.get_text(" ", strip=True)
            match = re.search(r"\b\d\d\.\d\d\.\d\d\b", text)
            day = datetime.strptime(match[0], "%d.%m.%y").date() if match else None
        if day and day < today - timedelta(days=2):
            continue
        result[url] = Item(
            "北京大学" if pku else "马普所",
            url,
            title[:300],
            "",
            day.isoformat() if day else "",
        )
    return list(result.values())


def detail(data: bytes, entry: Item) -> Item:
    soup = BeautifulSoup(data.decode("utf-8"), "html.parser")
    article = soup.select_one(".capusList" if entry.source == "北京大学" else "article")
    if not article:
        raise NewsError("会议详情缺少正文")
    text = compact(article.get_text(" ", strip=True))
    if len(text) < 40:
        raise NewsError("会议详情内容不完整")
    return Item(entry.source, entry.url, entry.title, text[:2800], entry.date_hint)


def search_items(data: dict, name: str) -> list[Item]:
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise NewsError("Tavily 响应格式异常")
    items = {}
    for hit in data["results"]:
        if not isinstance(hit, dict):
            continue
        url = clean_url(hit.get("url"))
        title, text = hit.get("title"), hit.get("content")
        if (
            url
            and isinstance(text, str)
            and text.strip()
            and isinstance(title, str)
            and title.strip()
        ):
            items[url] = Item(
                name,
                url,
                compact(title)[:300],
                compact(text)[:1800],
                str(hit.get("published_date") or "")[:50],
            )
    if data["results"] and not items:
        raise NewsError("Tavily 未返回可用的链接或正文")
    return list(items.values())


async def read_bytes(response):
    data = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise NewsError("来源响应过大")
    return bytes(data)


class Sources:
    def __init__(self, http: aiohttp.ClientSession, config):
        self.http = http
        self.config = config

    async def get(self, url):
        async with self.http.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise NewsError(f"订阅 HTTP {response.status}")
            return await read_bytes(response)

    async def papers(self, today):
        return await asyncio.to_thread(parse_arxiv, await self.get(ARXIV), today)

    async def calendar(self, base, today):
        entries = await asyncio.to_thread(meetings, await self.get(base), base, today)
        rows = []
        failures = 0
        for entry in entries:
            try:
                rows.append(
                    await asyncio.to_thread(detail, await self.get(entry.url), entry)
                )
            except SOURCE_ERRORS:
                failures += 1
        return rows, (f"{failures} 条会议详情读取失败" if failures else "")

    async def search(self, name, query):
        for key in tavily_keys(self.config()):
            async with self.http.post(
                "https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "query": query[:390],
                    "topic": "general",
                    "search_depth": "basic",
                    "time_range": "week",
                    "include_published_date": True,
                    "max_results": 8,
                },
                allow_redirects=False,
            ) as response:
                if response.status == 200:
                    return search_items(json.loads(await read_bytes(response)), name)
                if response.status not in (401, 402, 403, 429, 432, 433):
                    raise NewsError(f"Tavily HTTP {response.status}")
        raise NewsError("请检查 Tavily 密钥或剩余额度")

    async def collect(self, name, today):
        if name == "arXiv":
            return await self.papers(today), ""
        if name in ("北京大学", "马普所"):
            return await self.calendar(PKU if name == "北京大学" else MIS, today)
        return await self.search(name, QUERIES[name]), ""
