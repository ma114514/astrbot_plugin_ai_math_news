import json
import unittest
from datetime import date
from unittest.mock import AsyncMock

from astrbot_plugin_ai_math_news.review import parse, review
from astrbot_plugin_ai_math_news.settings import NewsError
from astrbot_plugin_ai_math_news.sources import Item

QUOTE = "Our search finds a new bound"
SOURCE = Item("arXiv", "https://arxiv.org/abs/2612.12345", "AI in graph theory", QUOTE)
BASE = {
    "ids": [1],
    "primary": 1,
    "basis": "paper",
    "score": 95,
    "kind": "flash",
    "title": "新界限",
    "summary": "数学研究进展" * 20,
    "verification": "预印本，暂未查到独立验证",
    "quote": QUOTE,
}


def reply(**kwargs):
    return json.dumps(
        {"stories": [{**BASE, **kwargs}], "hold": [], "skip": []}, ensure_ascii=False
    )


class ReviewTest(unittest.IsolatedAsyncioTestCase):
    def test_valid(self):
        fence = chr(96) * 3
        decision = parse(fence + "json\n" + reply() + "\n" + fence, [SOURCE])
        text = decision.stories[0].format([SOURCE])
        self.assertIn(SOURCE.url, text)
        self.assertIn("暂未查到独立验证", text)
        self.assertNotIn(QUOTE, text)

    def test_invalid(self):
        for row in [
            {"ids": [2]},
            {"primary": True},
            {"score": True},
            {"quote": "fake quotation"},
            {"basis": "media"},
            {"verification": ""},
            {"ids": [1, 1]},
            {"title": "标题[CQ:at]"},
            {"summary": "中文" * 48},
            {"summary": "标题" * 80},
            {"summary": "a" * 112},
            {"summary": "https://example.com/" + "文" * 110},
        ]:
            with self.subTest(row=row), self.assertRaises(NewsError):
                parse(reply(**row), [SOURCE])
        for bad in ("", "[]", "{}", "not JSON", "null", None, reply()):
            with self.assertRaises(NewsError):
                parse(bad, [SOURCE, SOURCE])

    def test_source_rules(self):
        secondary = Item(
            "Tavily 中文", "https://www.bilibili.com/video/a", "消息", QUOTE
        )
        self.assertEqual(parse(reply(), [secondary]).hold, [1])
        self.assertEqual(
            parse(reply(basis="organizer"), [SOURCE]).stories[0].kind, "daily"
        )

    def test_merge(self):
        second = Item("Tavily", "https://example.org/report", "新闻", QUOTE)
        (story,) = parse(reply(ids=[1, 2]), [SOURCE, second]).stories
        self.assertNotIn(second.url, story.format([SOURCE, second]))

    async def test_editorial_inputs(self):
        course = Item(
            "北京大学",
            "https://math.pku.edu.cn/course",
            "Mathematics for AI Safety",
            "AI safety from mathematics",
        )
        response = json.dumps({"stories": [], "hold": [1], "skip": [2]})
        generate = AsyncMock(side_effect=["bad", response])
        result = await review(
            generate, [SOURCE, course], ["昨日成果"], date(2026, 12, 26)
        )
        self.assertEqual((result.hold, result.skip), ([1], [2]))
        self.assertEqual(generate.await_count, 2)
        prompt = generate.call_args.args[0]
        self.assertIn("数学支撑 AI", prompt)
        self.assertIn("昨日成果", prompt)
        self.assertIn("2026-12-19", prompt)

    async def test_bounded_repair(self):
        generate = AsyncMock(return_value="{}")
        with self.assertRaises(NewsError):
            await review(generate, [SOURCE], [], date.today())
        self.assertEqual(generate.await_count, 2)

    async def test_one_bad_summary_does_not_block_other_news(self):
        result = {
            "stories": [BASE, dict(BASE, primary=2, ids=[2], summary="太短")],
            "hold": [],
            "skip": [],
        }
        model = AsyncMock(return_value=json.dumps(result))
        decision = await review(model, [SOURCE, SOURCE], [], date.today())
        self.assertIn("100", decision.error)
        self.assertEqual([s.primary for s in decision.stories], [1])
        self.assertEqual(model.await_count, 2)
