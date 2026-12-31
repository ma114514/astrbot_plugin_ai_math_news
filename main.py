"""AstrBot entry point. The delivery loop runs even when a provider is slow."""

import asyncio
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, StarTools

from .review import SYSTEM, Review, review
from .settings import BJ, PLUGIN, NewsError, Settings, reason
from .sources import QUERIES, SOURCE_ERRORS, Sources
from .store import BATCH, Store

SOURCE_NAMES = ("arXiv", "北京大学", "马普所", *QUERIES)
FAILURE_LIMIT = 2


def now():
    return int(time.time())


class MathNews(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.tasks = []
        self.http = None
        self.paused = "尚未初始化"
        self.wake = asyncio.Event()

    async def initialize(self):
        if self.tasks:
            return
        try:
            self.settings = Settings.load(self.config)
            if not self.settings.groups:
                self.paused = "未选择目标 QQ 群，已暂停"
                return
            self.store = Store(Path(StarTools.get_data_dir(PLUGIN)) / "news.sqlite3")
            await asyncio.to_thread(self.store.initialize)
        except (OSError, sqlite3.Error, NewsError, RuntimeError, KeyError) as exc:
            self.paused = f"启动失败 · {reason(exc)}"
            logger.error("[%s] %s", PLUGIN, self.paused)
            return
        self.paused = ""
        self.http = aiohttp.ClientSession(
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=25),
            headers={"User-Agent": "AstrBot-AIMathNews/0.2.0"},
        )
        self.sources = Sources(self.http, self.context.get_config)
        self.tasks = [
            asyncio.create_task(self._schedule(), name=PLUGIN + "-scan"),
            asyncio.create_task(self._outbox(), name=PLUGIN + "-send"),
        ]

    async def terminate(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        if self.http:
            await self.http.close()
            self.http = None
        self.paused = "已暂停"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("数学新闻状态")
    async def status(self, event: AstrMessageEvent):
        """查看新闻采集、筛选和发送状态。"""
        try:
            message = self.paused or await asyncio.to_thread(self.store.status)
        except (OSError, sqlite3.Error) as exc:
            message = "无法读取新闻记录，请检查插件数据目录 · " + reason(exc)
        yield event.plain_result(message).use_t2i(False).use_markdown(False)

    async def _generate(self, prompt):
        provider = self.settings.provider
        if not provider:
            default = await self.context.get_using_provider_async()
            if not default:
                raise NewsError("请在插件配置选择文本模型")
            provider = default.meta().id
        result = await asyncio.wait_for(
            self.context.llm_generate(
                chat_provider_id=provider, prompt=prompt, system_prompt=SYSTEM
            ),
            90,
        )
        return result.completion_text

    async def _collect(self, name, today):
        try:
            rows, error = await self.sources.collect(name, today)
        except SOURCE_ERRORS as exc:
            rows, error = [], reason(exc)
        if error:
            logger.warning("[%s] %s · %s", PLUGIN, name, error)
        return name, rows, error

    async def _scan(self):
        stamp = now()
        today = datetime.fromtimestamp(stamp, BJ).date()
        await asyncio.to_thread(self.store.begin, stamp)
        errors = []
        try:
            results = await asyncio.gather(
                *(self._collect(name, today) for name in SOURCE_NAMES)
            )
            # Prefer direct material if search results cite the same URL.
            for name, rows, error in results:
                await asyncio.to_thread(self.store.ingest, name, rows, error, stamp)
            leads = await asyncio.to_thread(self.store.followups, stamp)
            if leads:
                more = []
                failures = []
                for lead in leads:
                    try:
                        more.extend(
                            await self.sources.search(
                                "Tavily 复查",
                                lead.title[:180]
                                + " original paper arXiv research announcement",
                            )
                        )
                    except SOURCE_ERRORS as exc:
                        failures.append(reason(exc))
                await asyncio.to_thread(
                    self.store.ingest,
                    "Tavily 复查",
                    more,
                    ", ".join(dict.fromkeys(failures)),
                    stamp,
                )
            items = await asyncio.to_thread(self.store.candidates, stamp)
            failures_in_a_row = 0
            for start in range(0, len(items), BATCH):
                batch = items[start : start + BATCH]
                recent = await asyncio.to_thread(self.store.recent, now())
                try:
                    decision = await review(self._generate, batch, recent, today)
                except Exception as exc:  # Each provider has its own SDK exceptions.
                    decision = Review([], [], [], reason(exc))
                if decision.error:
                    errors.append(decision.error)
                await asyncio.to_thread(
                    self.store.apply, batch, decision, self.settings.groups, now()
                )
                if decision.stories:
                    self.wake.set()
                if decision.stories or decision.hold or decision.skip:
                    failures_in_a_row = 0
                else:
                    failures_in_a_row += 1
                    if failures_in_a_row >= FAILURE_LIMIT:
                        errors.append(
                            f"连续 {FAILURE_LIMIT} 批无有效结果，本轮停止筛选"
                        )
                        break
        except asyncio.CancelledError:
            errors.append("本轮中断")
            raise
        except Exception as exc:  # noqa: BLE001 - provider SDKs have no shared exception base, never log their payloads
            errors.append(reason(exc))
        finally:
            error = "；".join(dict.fromkeys(errors))[:250]
            if error:
                logger.warning("[%s] 本轮未完成 · %s", PLUGIN, error)
            await asyncio.to_thread(self.store.finish, now(), error)

    async def _schedule(self):
        while True:
            start = time.monotonic()
            try:
                await self._scan()
            except (OSError, sqlite3.Error) as exc:
                logger.error("[%s] 检查失败 · %s", PLUGIN, reason(exc))
            await asyncio.sleep(
                max(60, self.settings.interval - (time.monotonic() - start))
            )

    async def _deliver(self, issue, target, body):
        platform = self.context.get_platform_inst(target.split(":", 1)[0])
        available = platform is not None and platform.meta().name == "aiocqhttp"
        if not await asyncio.to_thread(self.store.claim, issue, target):
            return
        state, error = "pending", "找不到 OneBot 接入"
        if available:
            try:
                ok = await asyncio.wait_for(
                    self.context.send_message(
                        target, MessageChain(chain=[Plain(body)])
                    ),
                    30,
                )
                state, error = ("sent", "") if ok else ("pending", "未找到目标平台")
            except (ApiNotAvailable, ActionFailed) as exc:
                error = reason(exc)
            except Exception as exc:  # noqa: BLE001 - any other transport failure has ambiguous delivery
                # No reliable acknowledgement. Blind retries can duplicate the message.
                state, error = "unknown", reason(exc)
        if error:
            logger.warning(
                "[%s] %s 群尾号 %s · %s · %s", PLUGIN, issue, target[-4:], state, error
            )
        await asyncio.to_thread(self.store.sent, issue, target, state, now(), error)

    async def _dispatch(self):
        await asyncio.to_thread(self.store.digest, self.settings, now())
        jobs = await asyncio.to_thread(self.store.due, self.settings.groups, now())
        for job in jobs:
            try:
                await self._deliver(*job)
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
                logger.error("[%s] 投递记录异常 · %s", PLUGIN, reason(exc))

    async def _outbox(self):
        while True:
            self.wake.clear()
            try:
                await self._dispatch()
            except (OSError, sqlite3.Error) as exc:
                logger.error("[%s] 发送检查失败 · %s", PLUGIN, reason(exc))
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=20)
            except TimeoutError:
                pass
