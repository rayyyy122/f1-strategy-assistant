"""长期记忆检索与注入文本（Phase 1 / M1-3）。

按用户、实体、赛季和有效期筛选可注入的记忆，并渲染成带来源与日期的注入块。
三条硬规则：
- 开关关闭或归属不明时不碰存储（不读不写）；
- 只注入「生效且未过期」的记录，待核、已替代、已撤销一律不注入；
- 检索失败时记警告并返回空结果，让原有分析继续。
"""

from __future__ import annotations

import logging
import re

from ..config import long_term_memory_enabled, memory_max_records, memory_max_tokens
from . import long_term_store as store

logger = logging.getLogger(__name__)

_HEADER = "## 用户长期记忆（用户此前明确纠正；当前对话中的明确说法优先）"


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def estimate_tokens(text: str) -> int:
    """粗略估算 token：中日韩字符按 1 个算，其余按 4 个字符 1 个算。"""
    raw = str(text or "")
    cjk = len(re.findall(r"[\u4e00-\u9fff]", raw))
    rest = len(raw) - cjk
    return cjk + (rest + 3) // 4


def _line(record: dict) -> str:
    kind = "个人偏好" if record.get("kind") == store.KIND_PREFERENCE else "比赛事实"
    attribute = f"的{record['attribute']}" if record.get("attribute") else ""
    source = record.get("source_session_id") or "未知会话"
    date = (record.get("created_at") or "")[:10]
    return f"- 「{record['entity']}」{attribute} = {record['value']}（{kind}，来源会话 {source}，{date}）"


def render_memory_block(records) -> str:
    """渲染注入块；没有记录时返回空串。"""
    lines = [_line(r) for r in records or []]
    if not lines:
        return ""
    return _HEADER + "\n" + "\n".join(lines)


def _scope_matches(scope: dict, season, round_num) -> bool:
    """记录声明了赛季/轮次、而当前上下文明确不同时不注入；上下文未知时不过滤。"""
    for key, expected in (("season", season), ("round", round_num)):
        if key in scope and expected is not None and _norm(scope[key]) != _norm(expected):
            return False
    return True


def retrieve(owner_id, text, *, history=None, season=None, round_num=None, now=None) -> list[dict]:
    """按用户、实体、赛季与有效期筛选可注入的记忆。

    text：当前 prompt（可拼上路由识别出的车队/车手/赛事名），用来判断提到了哪些实体。
    """
    if not long_term_memory_enabled():
        return []
    if not (owner_id or "").strip():
        return []  # 归属不明：个人记忆停用，不读存储

    try:
        records = store.list_injectable(owner_id, now=now)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"长期记忆检索失败，继续原有分析: {e}")
        return []

    haystack = _norm(" ".join(
        [str(text or "")]
        + [str(m.get("content", "")) for m in (history or []) if m.get("role") == "user"]
    ))
    matched = [
        r for r in records
        if _norm(r["entity"]) and _norm(r["entity"]) in haystack
        and _scope_matches(r.get("scope") or {}, season, round_num)
    ]
    matched.sort(key=lambda r: (r.get("created_at") or "", r["id"]), reverse=True)

    budget = memory_max_tokens()
    limit = memory_max_records()
    chosen: list[dict] = []
    used = estimate_tokens(_HEADER)
    for record in matched:
        if len(chosen) >= limit:
            break
        cost = estimate_tokens(_line(record))
        if used + cost > budget:
            continue
        used += cost
        chosen.append(record)
    return chosen
