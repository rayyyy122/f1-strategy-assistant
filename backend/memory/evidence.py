"""工具证据记录 —— 轨迹里保存 Agent 实际调用过的工具及其结果。

每条证据包含：工具名、数据来源、调用时间、入参、结构化结果。
评估端据此做数字溯源：答案里的数字能否在工具返回的数据里找到，
找不到时区分「与证据冲突」和「证据缺失」。

来源说明写在 TOOL_SOURCES 里：工具名 → 数据来源。未登记的工具标为 unknown，
不猜来源。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

# 工具名 → 数据来源（只登记事实，不推断）
TOOL_SOURCES: dict[str, str] = {
    "get_weather_forecast": "OpenF1 练习赛天气测量",
    "get_practice_longruns": "OpenF1 练习赛圈速",
    "get_qualifying_results": "Jolpica 排位赛结果",
    "get_driver_form": "Jolpica 车手积分榜",
    "lookup_race": "Jolpica 赛历",
    "lookup_team": "Jolpica 赛季阵容",
    "lookup_driver": "Jolpica 赛季阵容",
    "list_season_teams": "Jolpica 赛季阵容",
    "load_actual_race_result": "OpenF1 / Jolpica 正赛结果",
    "get_circuit_profile": "本地赛道知识库",
    "get_historical_strategies": "本地历史策略知识库",
    "calc_degradation_curve": "本地计算（入参来自上游工具或 Agent）",
    "estimate_stint_length": "本地计算（入参来自上游工具或 Agent）",
    "compare_prediction_vs_actual": "本地计算（预测 vs 实际结果）",
    "web_search": "DeepSeek Search",
    "fetch_page": "网页抓取",
}

UNKNOWN_SOURCE = "unknown"

# 单条证据的结果上限：超过则压缩长列表与长字符串，并标记 truncated
MAX_RESULT_CHARS = 8000
MAX_LIST_ITEMS = 20
MAX_STRING_CHARS = 300


def tool_source(tool_name: str) -> str:
    """工具的数据来源；未登记时返回 unknown。"""
    return TOOL_SOURCES.get(tool_name, UNKNOWN_SOURCE)


def _compact(value: Any, depth: int = 0) -> Any:
    """压缩过大的结果：长列表截断、长字符串截断，保持结构不变。"""
    if isinstance(value, str):
        return value if len(value) <= MAX_STRING_CHARS else value[:MAX_STRING_CHARS] + "…"
    if isinstance(value, list):
        items = [_compact(v, depth + 1) for v in value[:MAX_LIST_ITEMS]]
        if len(value) > MAX_LIST_ITEMS:
            items.append({"_truncated_items": len(value) - MAX_LIST_ITEMS})
        return items
    if isinstance(value, dict):
        return {k: _compact(v, depth + 1) for k, v in value.items()}
    return value


def compact_result(result: Any) -> tuple[Any, bool]:
    """结果超过上限时压缩，返回 (结果, 是否被压缩)。"""
    try:
        serialized = json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)[:MAX_RESULT_CHARS], True
    if len(serialized) <= MAX_RESULT_CHARS:
        return result, False
    return _compact(result), True


def build_evidence_record(
    agent: str,
    tool: str,
    params: dict,
    result: Any,
    called_at: str | None = None,
) -> dict:
    """构造一条工具证据记录。"""
    compacted, truncated = compact_result(result)
    record = {
        "agent": agent,
        "tool": tool,
        "source": tool_source(tool),
        "called_at": called_at or datetime.now().isoformat(timespec="seconds"),
        "params": params or {},
        "result": compacted,
    }
    if truncated:
        record["truncated"] = True
    if isinstance(compacted, dict) and "error" in compacted:
        record["error"] = str(compacted["error"])
    return record


def collect_evidence(*outputs) -> list[dict]:
    """从多个 AgentOutput（或 None）汇总工具证据，保持调用顺序。"""
    records: list[dict] = []
    for output in outputs:
        if output is None:
            continue
        records.extend(getattr(output, "tool_evidence", None) or [])
    return records
