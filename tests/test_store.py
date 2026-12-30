import unittest
from datetime import datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory

from astrbot_plugin_ai_math_news.review import Review, Story
from astrbot_plugin_ai_math_news.settings import BJ, Settings
from astrbot_plugin_ai_math_news.sources import Item
from astrbot_plugin_ai_math_news.store import DAY, Store

GROUPS = ("a:GroupMessage:1234", "b:GroupMessage:5678")
CONFIG = Settings(GROUPS, "", 10800, time(20), 5)
CUT = int(datetime(2026, 12, 26, 20, tzinfo=BJ).timestamp())
NOW = CUT - 7200


def paper(i):
    return Item(
        "arXiv", f"https://arxiv.org/abs/2612.{i:05d}", f"研究进展{i}", "原文摘要"
    )


class StoreTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "db")
        self.store.initialize()
        self.store.begin(NOW)

    def add(self, i, kind="daily", item=None, stamp=NOW):
        row = item or paper(i)
        self.store.ingest(row.source, [row], "", stamp)
        story = Story([1], 1, kind, i, row.title, "正文", "预印本")
        self.store.apply([row], Review([story], [], []), GROUPS, stamp)

    def test_digest_freeze_and_reload(self):
        for i in range(1, 8):
            self.add(i)
        self.store.digest(CONFIG, CUT - 1)
        self.assertEqual(self.store.due(GROUPS, CUT), [])
        self.store.digest(CONFIG, CUT)
        self.store.initialize()
        self.store.digest(CONFIG, CUT + 10)
        jobs = self.store.due(GROUPS, CUT + 10)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0][2], jobs[1][2])
        self.assertEqual(
            [x for x in jobs[0][2].splitlines() if x.startswith("https")],
            [paper(i).url for i in [7, 6, 5, 4, 3]],
        )
        self.add(9, stamp=CUT + 1)
        self.store.digest(CONFIG, CUT + 20)
        self.store.digest(CONFIG, CUT + DAY)
        msg = self.store.due(GROUPS, CUT + DAY)[0][2]
        self.assertIn(paper(9).url, msg)
        self.assertNotIn(paper(1).url, msg)

    def test_empty_digest(self):
        self.store.digest(CONFIG, CUT)
        self.assertFalse(self.store.due(GROUPS, CUT))
        self.add(4, stamp=CUT + 2)
        self.store.digest(CONFIG, CUT + 3)
        self.assertFalse(self.store.due(GROUPS, CUT + 3))

    def test_repost_different_language_title(self):
        self.add(1, "flash")
        self.add(
            2,
            item=Item(
                "Tavily 中文",
                "https://example.org/1",
                "另一标题",
                "详见 arXiv:2612.00001v2",
            ),
        )
        self.add(
            3, item=Item("Tavily 英文", "https://example.org/2", "研究进展 1！", "转载")
        )
        self.store.digest(CONFIG, CUT)
        jobs = self.store.due(GROUPS, CUT)
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(j[0].startswith("快讯") for j in jobs))
        self.assertEqual(self.store.recent(CUT), [paper(1).title])

    def test_group_claim_and_retry(self):
        self.add(2, "flash")
        issue, target, _ = self.store.due(GROUPS, NOW)[0]
        self.assertTrue(self.store.claim(issue, target))
        self.assertFalse(self.store.claim(issue, target))
        self.store.sent(issue, target, "sent", NOW)
        group = GROUPS[1]
        self.assertTrue(self.store.claim(issue, group))
        self.store.sent(issue, group, "pending", NOW, "offline")
        self.assertFalse(self.store.due(GROUPS, NOW + 599))
        self.assertFalse(self.store.due([target], NOW + 600))
        self.assertEqual([j[1] for j in self.store.due(GROUPS, NOW + 600)], [group])
        self.assertIn("待重试", self.store.status())
        self.assertFalse(self.store.due(GROUPS, NOW + DAY))
        self.assertIn("停止重试", self.store.status())

    def test_interrupt(self):
        self.add(1, "flash")
        issue, target, _ = self.store.due(GROUPS, NOW)[0]
        self.store.claim(issue, target)
        self.store.initialize()
        self.assertIn("待确认", self.store.status())
        self.assertEqual(len(self.store.due(GROUPS, NOW)), 1)

    def test_preserve_unresolved(self):
        rows = [paper(1), paper(2)]
        self.store.ingest("arXiv", rows, "", NOW)
        self.store.apply(rows, Review([], [], [1], "invalid"), GROUPS, NOW)
        self.assertEqual(self.store.candidates(NOW), rows[1:])

    def test_direct_evidence_priority(self):
        row = paper(1)
        snippet = Item("Tavily 中文", row.url, "标题", "摘要" * 80)
        self.store.ingest("Tavily 中文", [snippet], "", NOW)
        self.store.ingest("arXiv", [row], "", NOW)
        self.store.ingest("Tavily 中文", [snippet], "", NOW)
        self.assertEqual(self.store.candidates(NOW), [row])

    def test_failure_vs_empty(self):
        self.store.ingest("arXiv", [], "", NOW)
        self.store.ingest("Tavily 中文", [], "额度不足", NOW)
        self.store.finish(NOW, "模型未返回 JSON")
        msg = self.store.status()
        self.assertIn("额度不足", msg)
        self.assertIn("模型未返回 JSON", msg)
        self.assertIn("arXiv  0 条", msg)
        self.store.begin(NOW + 60)
        self.store.ingest("Tavily 中文", [], "", NOW + 60)
        self.assertNotIn("额度不足", self.store.status())

    def test_holds_recheck_expire(self):
        rows = [paper(i) for i in range(3)]
        self.store.ingest("arXiv", rows, "", NOW)
        self.store.ingest("arXiv", rows, "", NOW)
        self.assertEqual(self.store.candidates(NOW), rows)
        self.store.apply(rows, Review([], [1, 2, 3], []), GROUPS, NOW)
        self.assertEqual(self.store.followups(NOW + 1), rows[:2])
        self.assertEqual(self.store.followups(NOW + 2), rows[2:])
        self.assertFalse(self.store.followups(NOW + 3))
        self.assertFalse(self.store.candidates(NOW + 10))
        self.assertEqual(len(self.store.candidates(NOW + 21600)), 3)
        self.store.begin(NOW + 4 * DAY)
        self.assertFalse(self.store.candidates(NOW + 4 * DAY))
