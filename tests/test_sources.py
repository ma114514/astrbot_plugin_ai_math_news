import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

from astrbot_plugin_ai_math_news.settings import (
    NewsError,
    Settings,
    reason,
    tavily_keys,
)
from astrbot_plugin_ai_math_news.sources import (
    MIS,
    PKU,
    Item,
    Sources,
    clean_url,
    detail,
    meetings,
    parse_arxiv,
    read_bytes,
    search_items,
)

TODAY = date(2026, 12, 26)
SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text()
)
DEFAULTS = {k: v["default"] for k, v in SCHEMA.items()}
CFG = {
    "provider_settings": {
        "web_search": True,
        "websearch_provider": "tavily",
        "websearch_tavily_key": ["first", "second", "first"],
    }
}


class SettingsTest(unittest.TestCase):
    def test_schema(self):
        self.assertEqual(SCHEMA["target_groups"]["_special"], "umo")
        self.assertEqual(SCHEMA["target_groups"]["type"], "list")
        settings = Settings.load(DEFAULTS)
        self.assertEqual(
            (
                settings.interval,
                settings.daily.isoformat(),
                settings.limit,
                settings.groups,
            ),
            (10800, "20:00:00", 5, ()),
        )

    def test_routes(self):
        config = dict(
            DEFAULTS,
            target_groups=[
                "a:GroupMessage:100_300",
                "a:GroupMessage:300",
                "b:GroupMessage:400",
            ],
        )
        self.assertEqual(
            Settings.load(config).groups, ("a:GroupMessage:300", "b:GroupMessage:400")
        )

    def test_invalid(self):
        for name, value in (
            ("target_groups", ["a:FriendMessage:3"]),
            ("target_groups", ["bad"]),
            ("target_groups", "test"),
            ("interval_minutes", 0),
            ("daily_limit", True),
            ("daily_limit", 6),
            ("daily_time", "24:00"),
            ("daily_time", "8:30"),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(NewsError):
                Settings.load({**DEFAULTS, name: value})

    def test_keys(self):
        self.assertEqual(tavily_keys(CFG), ["first", "second"])
        for config in (
            {},
            {
                "provider_settings": dict(
                    CFG["provider_settings"], websearch_tavily_key=[]
                )
            },
        ):
            with self.assertRaises(NewsError):
                tavily_keys(config)
        self.assertNotIn("secret", reason(RuntimeError("secret")))


class ParserTest(unittest.TestCase):
    def test_feed_signal_and_age(self):
        rows = """<rss xmlns:dc="dc"><channel><title>math</title><pubDate>Fri, 25 Dec 2026 00:00:00 -0500</pubDate>
        <item><title>Graphs</title><description>AI discovers a counterexample</description><dc:creator>Ada</dc:creator>
        <link>https://arxiv.org/abs/2612.34567v2</link></item>
        <item><title>Formalism</title><description>Symbolic algebra</description><link>https://arxiv.org/abs/2612.34568</link></item>
        <item><title>AI</title><description>theorem</description><link>https://arxiv.org/abs/2501.10000</link>
        <pubDate>Fri, 01 Jan 2021 00:00:00 +0000</pubDate></item></channel></rss>"""
        self.assertEqual(
            parse_arxiv(rows.encode(), TODAY),
            [
                Item(
                    "arXiv",
                    "https://arxiv.org/abs/2612.34567",
                    "Graphs",
                    "Ada AI discovers a counterexample",
                    "2026-12-25",
                )
            ],
        )

    def test_feed_errors_and_empty(self):
        for data in (b"<!DOCTYPE x><rss/>", b"<html/>"):
            with self.assertRaises(NewsError):
                parse_arxiv(data, TODAY)
        self.assertEqual(
            parse_arxiv(b"<rss><channel><title>math</title></channel></rss>", TODAY), []
        )

    def test_pku(self):
        data = """<li><span class="dateLeft"><i>04</i><strong>2027.01</strong></span>
        <div class="subAcademic_info"><a href="a.htm">AI × Math 论坛</a><a href="//other.org/z">AI</a></div></li>"""
        (item,) = meetings(data.encode(), PKU, TODAY)
        self.assertEqual(item.date_hint, "2027-01-04")
        self.assertEqual(item.url, "https://math.pku.edu.cn/kxyj/xzky/a.htm")
        self.assertEqual(meetings(data.encode(), PKU, date(2027, 2, 1)), [])
        info = detail(
            (
                '<div class="capusList"><script>IGNORE</script><p>'
                + "自动猜想与研究报告" * 9
                + "</p></div>"
            ).encode(),
            item,
        )
        self.assertNotIn("IGNORE", info.text)
        self.assertIn("研究报告", info.text)

    def test_mis(self):
        data = b'<div>23.01.27<h3><a href="/events/series/a"><span>AI4Math</span><span class="show-on-desktop">AI4Math</span></a></h3></div>'
        (item,) = meetings(data, MIS, TODAY)
        self.assertEqual((item.title, item.date_hint), ("AI4Math", "2027-01-23"))
        self.assertIn(
            "Abstract",
            detail(
                b"<article>Abstract: artificial intelligence for mathematics</article>",
                item,
            ).text,
        )
        with self.assertRaises(NewsError):
            meetings(b"<html/>", MIS, TODAY)
        with self.assertRaises(NewsError):
            detail(b"<html/>", item)

    def test_urls(self):
        for raw in (
            "file:///etc/passwd",
            "https://127.0.0.1/",
            "http://user@site.org",
            "https://bad.site/[CQ:at]",
            "https://a.com/\na",
            None,
        ):
            self.assertEqual(clean_url(raw), "")
        self.assertEqual(
            clean_url("https://arxiv.org/pdf/2601.12345v1.pdf?ref=abc"),
            "https://arxiv.org/abs/2601.12345",
        )
        self.assertEqual(
            clean_url("https://ABC.org/r?utm_source=xx&id=2#x"),
            "https://abc.org/r?id=2",
        )

    def test_tavily_payload(self):
        for data in ({"results": [{}]}, {"error": "secret"}, []):
            with self.assertRaises(NewsError):
                search_items(data, "search")
        self.assertEqual(search_items({"results": []}, "search"), [])


def response(status, data):
    async def chunks(size):
        yield json.dumps(data).encode()

    result = MagicMock(status=status)
    result.content.iter_chunked = chunks
    result.__aenter__.return_value = result
    return result


class SearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_rotation(self):
        http = MagicMock()
        hit = {"url": "https://example.org/p", "title": "some", "content": "example"}
        http.post.side_effect = [
            response(429, {}),
            response(200, {"results": [hit, hit]}),
        ]
        rows = await Sources(http, lambda: CFG).search("Tavily 英文", "query")
        self.assertEqual(len(rows), 1)
        self.assertEqual(http.post.call_count, 2)
        params = http.post.call_args.kwargs
        self.assertEqual(params["headers"]["Authorization"], "Bearer second")
        self.assertFalse(params["allow_redirects"])
        self.assertEqual(params["json"]["time_range"], "week")

    async def test_denied(self):
        for code in (401, 500):
            http = MagicMock()
            http.post.return_value = response(code, {})
            with self.assertRaises(NewsError):
                await Sources(http, lambda: CFG).search("name", "test")

    async def test_limits(self):
        from unittest.mock import patch

        with (
            patch("astrbot_plugin_ai_math_news.sources.MAX_BYTES", 2),
            self.assertRaises(NewsError),
        ):
            await read_bytes(response(200, [1, 2, 3]))
