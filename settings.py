import re
from dataclasses import dataclass
from datetime import time, timedelta, timezone

PLUGIN = "astrbot_plugin_ai_math_news"
BJ = timezone(timedelta(hours=8))
GROUP = re.compile(r"([^:\s]+):GroupMessage:(?:[0-9]+_)?([1-9][0-9]*)")


class NewsError(Exception):
    """Only use for messages safe to show to the administrator."""


def reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, NewsError) else type(exc).__name__


@dataclass(frozen=True)
class Settings:
    groups: tuple[str, ...]
    provider: str
    interval: int
    daily: time
    limit: int

    @classmethod
    def load(cls, config):
        groups = []
        if not isinstance(config["target_groups"], list):
            raise NewsError("请在目标 QQ 群列表选择群会话")
        for raw in config["target_groups"]:
            match = GROUP.fullmatch(str(raw).strip())
            if not match:
                raise NewsError("目标列表包含无效会话，请只选择 OneBot QQ 群")
            groups.append(f"{match[1]}:GroupMessage:{match[2]}")
        interval, limit = config["interval_minutes"], config["daily_limit"]
        if type(interval) is not int or not 15 <= interval <= 1440:
            raise NewsError("检查间隔应为 15～1440 分钟")
        if type(limit) is not int or not 1 <= limit <= 5:
            raise NewsError("日报最多条数应为 1～5")
        clock = str(config["daily_time"]).strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
            raise NewsError("日报时间请使用 24 小时制 HH:MM")
        return cls(
            tuple(dict.fromkeys(groups)),
            str(config["llm_provider_id"]).strip(),
            interval * 60,
            time.fromisoformat(clock),
            limit,
        )


def tavily_keys(config):
    settings = config.get("provider_settings", {})
    if not settings.get("web_search") or settings.get("websearch_provider") != "tavily":
        raise NewsError("请在 AstrBot 默认配置启用 Tavily 联网搜索")
    keys = settings.get("websearch_tavily_key")
    if not isinstance(keys, list) or not (
        valid := [k.strip() for k in keys if isinstance(k, str) and k.strip()]
    ):
        raise NewsError("请在 AstrBot 默认配置填写 Tavily 密钥")
    return list(dict.fromkeys(valid))
