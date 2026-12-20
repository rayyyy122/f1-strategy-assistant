"""当前明确指令优先（M1-3c）。

长期偏好是「红牛指 Red Bull Racing」时，用户这次说「这次红牛指 Racing Bulls」，
注入块不能仍带着旧指代。这里用一次小模型调用判断：当前这句话是否**明确**给出了
与某条长期偏好不同的临时说法；命中的偏好在本次注入中排除，长期记录不动。

只处理个人偏好——事实有证据支撑，不因一句话改写。判断失败时原样返回，
宁可注入并靠注入块里的「当前说法优先」声明兜底。
"""

from __future__ import annotations

import asyncio
import json
import logging

from ..config import LLM_MODEL
from ..harness.retry import retry_async
from ..llm_client import get_client
from . import long_term_store as store

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """你是长期记忆冲突判定器。给定用户当前这句话和若干条长期偏好，判断这句话是否明确给出了与某条偏好不同的临时说法。

只输出 JSON：{"exclude": [编号, ...]}，编号是本次要排除的长期偏好。

规则：
- 只有当前这句话明确给出同一实体、同一属性的不同取值时才排除（例如长期偏好「红牛」指代 Red Bull Racing，用户这次说「这次红牛指 Racing Bulls」）。
- 话题相关、提问、假设语气都不算。
- 不确定就输出 {"exclude": []}，不要推测。"""


def _describe(record: dict) -> str:
    attribute = f"的{record['attribute']}" if record.get("attribute") else ""
    return f"「{record.get('entity')}」{attribute} = {record.get('value')}"


def _parse_exclude(text: str) -> list[int]:
    raw = text or ""
    if "```json" in raw:
        start = raw.index("```json") + 7
        end = raw.index("```", start)
        raw = raw[start:end]
    elif "{" in raw:
        start = raw.index("{")
        end = raw.rindex("}") + 1
        raw = raw[start:end]
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []
    exclude = data.get("exclude") if isinstance(data, dict) else None
    if not isinstance(exclude, list):
        return []
    return [i for i in exclude if isinstance(i, int)]


async def filter_overridden(prompt: str, records: list[dict]) -> list[dict]:
    """返回排除掉「被本次明确说法覆盖」的偏好后的记录。"""
    preferences = [r for r in records if r.get("kind") == store.KIND_PREFERENCE]
    if not preferences or not (prompt or "").strip():
        return records

    listing = "\n".join(f"{i}. {_describe(r)}" for i, r in enumerate(preferences, 1))
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": f"用户当前这句话：\n{prompt}\n\n长期偏好：\n{listing}"},
    ]
    kwargs: dict = {"model": LLM_MODEL, "max_tokens": 200, "messages": messages}
    if "reasoner" not in LLM_MODEL:
        kwargs["temperature"] = 0

    try:
        client = get_client()
        response = await retry_async(
            lambda: asyncio.to_thread(client.chat.completions.create, **kwargs),
            name="memory_override",
            attempts=2,
            base_delay=0.5,
            max_delay=2.0,
            timeout=30.0,
        )
        text = response.choices[0].message.content or ""
    except Exception as e:  # noqa: BLE001
        logger.warning(f"临时指代判断失败，按原样注入: {e}")
        return records

    indices = [i for i in _parse_exclude(text) if 1 <= i <= len(preferences)]
    if not indices:
        return records
    excluded = {preferences[i - 1].get("id") for i in indices}
    logger.info(f"本次明确说法覆盖了 {len(excluded)} 条长期偏好，本次不注入：{sorted(excluded)}")
    return [r for r in records if r.get("id") not in excluded]
