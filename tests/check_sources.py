"""Read only the three fixed public feeds. No model, search key or QQ session."""

import asyncio
from datetime import datetime

import aiohttp

from astrbot_plugin_ai_math_news.settings import BJ
from astrbot_plugin_ai_math_news.sources import SOURCE_ERRORS, Sources


async def main():
    today = datetime.now(BJ).date()
    async with aiohttp.ClientSession(
        trust_env=True,
        timeout=aiohttp.ClientTimeout(total=25),
        headers={"User-Agent": "AstrBot-AIMathNews/0.1.0"},
    ) as http:
        sources = Sources(http, dict)
        failed = False
        for name in ("arXiv", "北京大学", "马普所"):
            try:
                rows, error = await sources.collect(name, today)
                print(name, len(rows), error)
                failed |= bool(error)
            except SOURCE_ERRORS as exc:
                print(name, type(exc).__name__, str(exc)[:120])
                failed = True
        if failed:
            raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
