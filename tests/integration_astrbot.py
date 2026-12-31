"""Install the ZIP in AstrBot and run it against a simulated OneBot socket."""

import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PLUGIN = "astrbot_plugin_ai_math_news"
TARGET = "right:GroupMessage:200_1234"
BODY = "某研究团队在预印本中报告，利用人工智能引导的搜索方法构造出一个满足约束的有限图，为原有的图论猜想提供了反例。研究者先根据模型建议缩小搜索范围，再逐项检查图的结构和性质。若得到独立确认，这一结果将明确原猜想需要补充的适用条件。"


async def exercise(root: Path, archive: Path) -> None:
    from aiocqhttp.api_impl import ResultStore
    from aiocqhttp.exceptions import NetworkError
    from astrbot.api.event import AstrMessageEvent
    from astrbot.core import astrbot_config, db_helper, sp
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.umop_config_router import UmopConfigRouter
    from astrbot.core.platform.platform import Metric
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from astrbot.core.star.context import Context
    from astrbot.core.star.filter.permission import PermissionTypeFilter
    from astrbot.core.star.star_handler import star_handlers_registry
    from astrbot.core.star.star_manager import PluginManager

    class Peer:
        def __init__(self):
            self.requests = []
            self.fail = False
            self.reject_group = None

        async def send(self, data):
            operation = json.loads(data)
            self.requests.append(operation)
            if self.fail:
                raise NetworkError("simulated lost acknowledgement")
            reply = {
                "status": "ok",
                "retcode": 0,
                "data": {"message_id": len(self.requests)},
                "echo": operation["echo"],
            }
            if operation["params"]["group_id"] == self.reject_group:
                reply.update(status="failed", retcode=100)
            asyncio.get_running_loop().call_soon(ResultStore.add, reply)

    config = {"ws_reverse_host": "localhost", "ws_reverse_port": 0}
    adapters = [
        AiocqhttpAdapter({**config, "id": platform_id}, {}, asyncio.Queue())
        for platform_id in ("wrong", "right")
    ]
    wrong, right = Peer(), Peer()
    adapters[0].bot._wsr_api_clients["1000"] = wrong
    adapters[1].bot._wsr_api_clients["1001"] = right

    tavily_config = {
        **astrbot_config,
        "provider_settings": {
            "web_search": True,
            "websearch_provider": "tavily",
            "websearch_tavily_key": ["simulation"],
        },
    }
    router = UmopConfigRouter(sp)
    await router.initialize()
    profiles = AstrBotConfigManager(astrbot_config, router, sp)
    await profiles.initialize()
    context = Context(
        asyncio.Queue(),
        tavily_config,
        db_helper,
        Mock(),
        SimpleNamespace(platform_insts=adapters, get_insts=lambda: adapters),
        Mock(),
        Mock(),
        SimpleNamespace(default_persona=""),
        profiles,
        Mock(),
        Mock(),
    )
    context.get_using_provider_async = AsyncMock(
        return_value=SimpleNamespace(meta=lambda: SimpleNamespace(id="shared"))
    )
    context.llm_generate = AsyncMock()
    manager = PluginManager(context, astrbot_config)
    manager.reserved_plugin_path = str(root / "no-builtins")
    copy = root / archive.name
    shutil.copy2(archive, copy)
    with patch.object(Metric, "upload", new=AsyncMock()):
        await manager.install_plugin_from_file(str(copy))
    metadata = context.get_registered_star(PLUGIN)
    assert metadata.activated and isinstance(metadata.star_cls, metadata.star_cls_type)
    assert Path(metadata.module.__file__).is_relative_to(root / "data/plugins")
    assert not metadata.star_cls.tasks
    assert (
        metadata.config["daily_time"] == "20:00"
        and metadata.config["interval_minutes"] == 180
    )
    metadata.config["target_groups"] = [
        TARGET,
        "right:GroupMessage:1234",
        "right:GroupMessage:5678",
    ]
    metadata.config.save_config()

    clock = int(
        datetime(2026, 12, 26, 18, tzinfo=timezone(timedelta(hours=8))).timestamp()
    )
    rows = []
    source = importlib.import_module(f"data.plugins.{PLUGIN}.sources")
    quote = "A graph with the stated properties was found"

    def add(i):
        rows.append(
            source.Item(
                "arXiv", f"https://arxiv.org/abs/2612.{i:05d}", f"problem {i}", quote
            )
        )

    async def collect(name, today):
        if name == "Tavily 中文":
            raise TimeoutError("private API key")
        if name == "arXiv":
            return rows, ""
        return [], ""

    def answer(chat_provider_id, prompt, system_prompt):
        assert chat_provider_id == "shared"
        data = json.loads(prompt.splitlines()[-1])
        stories = []
        for item in data["items"]:
            number = int(item["title"].split()[-1])
            stories.append(
                {
                    "ids": [item["id"]],
                    "primary": item["id"],
                    "kind": "daily" if number == 2 else "flash",
                    "score": 90,
                    "basis": "paper",
                    "title": f"图论命题{number}的反例",
                    "summary": BODY,
                    "verification": "预印本，暂未查到独立验证",
                    "quote": quote,
                }
            )
        return SimpleNamespace(
            completion_text=json.dumps({"stories": stories, "hold": [], "skip": []})
        )

    context.llm_generate.side_effect = answer
    create = asyncio.create_task

    def pause(coro, *, name=None, context=None):
        if name and name.startswith(PLUGIN + "-"):
            coro.close()
            coro = asyncio.Event().wait()
        return create(coro, name=name, context=context)

    async def load():
        result = await manager.reload(PLUGIN)
        assert result == (True, None), result
        plugin = context.get_registered_star(PLUGIN).star_cls
        assert len(plugin.tasks) == 2, plugin.paused
        plugin.sources.collect = collect
        module = importlib.import_module(f"data.plugins.{PLUGIN}.main")
        module.now = lambda: clock
        return plugin

    with (
        patch.object(Metric, "upload", new=AsyncMock()),
        patch.object(asyncio, "create_task", side_effect=pause),
        patch(
            "aiohttp.ClientSession._request",
            side_effect=AssertionError("unexpected network"),
        ),
    ):
        add(1)
        add(2)
        plugin = await load()
        try:
            await plugin._scan()
            assert (
                "TimeoutError" in plugin.store.status()
                and "private" not in plugin.store.status()
            )
            assert context.llm_generate.await_count == 1, plugin.store.status()
            (handler,) = [
                h
                for h in star_handlers_registry
                if h.handler_name == "status" and PLUGIN in h.handler_module_path
            ]
            (permission,) = [
                f for f in handler.event_filters if isinstance(f, PermissionTypeFilter)
            ]
            assert not permission.filter(
                SimpleNamespace(is_admin=lambda: False), astrbot_config
            )
            assert permission.filter(
                SimpleNamespace(is_admin=lambda: True), astrbot_config
            )
            (outgoing,) = [
                m
                async for m in plugin.status(AstrMessageEvent.__new__(AstrMessageEvent))
            ]
            assert "日报候选 1" in outgoing.chain[0].text
            await plugin._dispatch()
            assert len(right.requests) == 2, (plugin.store.status(), right.requests)
            assert [req["params"]["group_id"] for req in right.requests] == [1234, 5678]
            for req in right.requests:
                assert req["action"] == "send_group_msg"
                message = str(req["params"]["message"])
                assert (
                    "快讯" in message
                    and BODY in message
                    and rows[0].url in message
                    and rows[1].url not in message
                )
            plugin = await load()
            await plugin._scan()
            clock += 7200
            await plugin._dispatch()
            assert len(right.requests) == 4 and context.llm_generate.await_count == 1
            for req in right.requests[2:]:
                message = str(req["params"]["message"])
                assert (
                    "日报" in message
                    and rows[1].url in message
                    and rows[0].url not in message
                )
            add(3)
            right.fail = True
            await plugin._scan()
            await plugin._dispatch()
            assert len(right.requests) == 6 and "待确认" in plugin.store.status(), (
                plugin.store.status()
            )
            right.fail = False
            clock += 1200
            plugin = await load()
            await plugin._dispatch()
            assert len(right.requests) == 6 and not wrong.requests
            add(4)
            await plugin._scan()
            adapters[1].bot._wsr_api_clients.clear()
            await plugin._dispatch()
            assert "待重试" in plugin.store.status(), plugin.store.status()
            adapters[1].bot._wsr_api_clients["1001"] = right
            clock += 601
            await plugin._dispatch()
            assert len(right.requests) == 8 and not wrong.requests
            add(5)
            context.llm_generate.side_effect = ValueError("private key")
            await plugin._scan()
            assert (
                "ValueError" in plugin.store.status()
                and "private key" not in plugin.store.status()
            )
            assert not plugin.store.candidates(clock)
            assert "筛选失败 1 条" in plugin.store.status()
            context.llm_generate.side_effect = answer
            before = context.llm_generate.await_count
            clock += 899
            plugin = await load()
            await plugin._scan()
            assert context.llm_generate.await_count == before
            clock += 1
            assert len(plugin.store.candidates(clock)) == 1
            await plugin._scan()
            assert context.llm_generate.await_count == before + 1
            assert "筛选失败" not in plugin.store.status()
            right.reject_group = 5678
            await plugin._dispatch()
            assert len(right.requests) == 10 and "待重试" in plugin.store.status()
            right.reject_group = None
            clock += 601
            await plugin._dispatch()
            assert (
                len(right.requests) == 11
                and right.requests[-1]["params"]["group_id"] == 5678
            )
        finally:
            await plugin.terminate()
            assert not plugin.tasks and plugin.http is None

    # Start both actual background loops with local responses only. No manual ticks.
    calls = []

    class Response:
        status = 200

        def __init__(self, content):
            self.content = self
            self.body = content

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def iter_chunked(self, size):
            yield self.body

    def get(session, url, **kwargs):
        if url == source.ARXIV:
            return Response(b"<rss><channel><title>math</title></channel></rss>")
        if url == source.PKU:
            return Response(
                b'<div class="subAcademic_info"><a href="a.htm">Algebra</a></div>'
            )
        assert url == source.MIS
        return Response(b'<h3><a href="/events/event/a">Algebra</a></h3>')

    def post(session, url, **kwargs):
        assert url == "https://api.tavily.com/search"
        assert kwargs["headers"]["Authorization"] == "Bearer simulation"
        calls.append(kwargs["json"]["query"])
        row = {
            "title": "problem 6",
            "url": "https://arxiv.org/abs/2612.00006",
            "content": quote,
        }
        return Response(json.dumps({"results": [row]}).encode())

    with (
        patch.object(Metric, "upload", new=AsyncMock()),
        patch(
            "aiohttp.ClientSession._request",
            side_effect=AssertionError("unexpected HTTP"),
        ),
        patch("aiohttp.ClientSession.get", new=get),
        patch("aiohttp.ClientSession.post", new=post),
        patch("time.time", return_value=clock + 3600),
    ):
        assert await manager.reload(PLUGIN) == (True, None)
        plugin = context.get_registered_star(PLUGIN).star_cls
        try:
            for _ in range(250):
                with plugin.store.db() as db:
                    count = db.execute(
                        "SELECT count(*) FROM delivery WHERE issue='快讯 6' AND state='sent'"
                    ).fetchone()[0]
                if count == 2:
                    break
                await asyncio.sleep(0.02)
            assert count == 2 and len(right.requests) == 13, (
                plugin.store.status(),
                len(right.requests),
                calls,
            )
            assert len(set(calls)) == 3 and not wrong.requests
            assert all("2612.00006" in str(r) for r in right.requests[-2:])
            assert "待确认" in plugin.store.status()
        finally:
            await plugin.terminate()

    # Exercise the actual installed batch loop, delivery claims and restart.
    with (
        patch.object(Metric, "upload", new=AsyncMock()),
        patch.object(asyncio, "create_task", side_effect=pause),
        patch(
            "aiohttp.ClientSession._request",
            side_effect=AssertionError("unexpected HTTP"),
        ),
    ):
        clock += 7200
        plugin = await load()
        try:
            rows.clear()
            for i in range(10, 22):
                add(i)
            context.llm_generate.reset_mock()

            def timeout_once(**kwargs):
                if context.llm_generate.await_count == 1:
                    raise TimeoutError("private batch details")
                return answer(**kwargs)

            context.llm_generate.side_effect = timeout_once
            before = len(right.requests)
            await plugin._scan()
            assert context.llm_generate.await_count == 2
            status = plugin.store.status()
            assert (
                "筛选失败 6 条" in status
                and "入选 6" in status
                and "private" not in status
            ), status
            assert not plugin.store.candidates(clock)
            assert [entry.url for entry in plugin.store.candidates(clock + 900)] == [
                row.url for row in rows[:6]
            ]
            await plugin._dispatch()
            sent = right.requests[before:]
            assert len(sent) == 12
            assert all(row.url not in str(sent) for row in rows[:6])
            assert all(sum(row.url in str(r) for r in sent) == 2 for row in rows[6:])
            plugin = await load()
            clock += 900
            await plugin._scan()
            await plugin._dispatch()
            assert context.llm_generate.await_count == 3
            assert len(right.requests) == before + 24
            assert all(
                sum(row.url in str(r) for r in right.requests[before:]) == 2
                for row in rows
            )
            assert "待筛选 0" in plugin.store.status()
            print(
                "Timeout in batch 1, batch 2 delivered to both groups, retry after reload delivered only the six failed items"
            )

            rows.clear()
            for i in range(30, 60):
                add(i)
            skipped = SimpleNamespace(
                completion_text=json.dumps(
                    {"stories": [], "hold": [], "skip": [1, 2, 3, 4, 5, 6]}
                )
            )
            context.llm_generate.reset_mock()
            context.llm_generate.side_effect = [
                TimeoutError(),
                skipped,
                RuntimeError("private response"),
                TimeoutError(),
            ]
            await plugin._scan()
            status = plugin.store.status()
            assert context.llm_generate.await_count == 4 and "连续 2 批" in status, (
                status
            )
            assert (
                "筛选失败 18 条" in status
                and "筛除 6" in status
                and "private" not in status
            )
            assert len(plugin.store.candidates(clock)) == 6
            with plugin.store.db() as db:
                for retry in db.execute("SELECT error FROM review_retry"):
                    assert retry["error"] in ("TimeoutError", "RuntimeError")
            clock += 900
            context.llm_generate.side_effect = None
            context.llm_generate.return_value = skipped
            await plugin._scan()
            assert (
                context.llm_generate.await_count == 8
                and not plugin.store.candidates(clock)
            )
            assert "待筛选 0" in plugin.store.status()
            print(
                "A valid batch reset the failure count. Two consecutive failures stopped the scan and left the last batch untouched"
            )

            rows.clear()
            for i in range(60, 78):
                add(i)
            context.llm_generate.reset_mock()
            context.llm_generate.return_value = SimpleNamespace(
                completion_text="invalid"
            )
            await plugin._scan()
            assert context.llm_generate.await_count == 4
            assert "筛选失败 12 条" in plugin.store.status()
            pending = plugin.store.candidates(clock)
            assert len(pending) == 6
            context.llm_generate.side_effect = asyncio.CancelledError()
            try:
                await plugin._scan()
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("scan swallowed cancellation")
            assert plugin.store.candidates(clock) == pending
            assert "本轮中断" in plugin.store.status() and not wrong.requests
            print(
                "Malformed response repair capped at one per batch. Cancellation preserved untouched inputs"
            )
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for folder in ("plugins", "config"):
            (root / "data" / folder).mkdir(parents=True, exist_ok=True)
        os.environ["ASTRBOT_ROOT"] = directory
        sys.path.insert(0, directory)
        archive = Path(sys.argv[1]).resolve()

        async def run():
            from astrbot.core import db_helper, sp

            try:
                await asyncio.wait_for(db_helper.initialize(), timeout=10)
                await sp.initialize()
                await asyncio.wait_for(exercise(root, archive), timeout=45)
            finally:
                await sp.close()
                await db_helper.engine.dispose()

        asyncio.run(run())
    from astrbot import __version__

    print(f"AstrBot {__version__} ZIP install and simulated OneBot checks passed.")
