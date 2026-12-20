"""当前明确指令优先（M1-3c / M1-3i）。

长期偏好是「红牛指 Red Bull Racing」时，用户这次说「这次红牛指 Racing Bulls」，
注入块不能仍带着旧指代。判定分两层：

1. **规则**（确定性、零模型调用）：本次明确给出同一实体、同一属性的不同临时说法
   → 直接排除。规则命中的排除不依赖模型，模型不可用时依然生效。
2. **模型**（只兜底规则没覆盖的偏好）：判断更复杂的表达是否构成临时改口。

只处理个人偏好——事实有证据支撑，不因一句话改写。模型调用失败、返回无效 JSON、
编号越界时，规则命中的排除照常生效，其余记录原样注入。

长期记录永远不改：这里只决定「本次注入哪些」。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from ..config import LLM_MODEL
from ..harness.logger import token_tracker
from ..harness.retry import retry_async
from ..llm_client import get_client
from . import long_term_store as store

logger = logging.getLogger(__name__)

_TEMP_MARKERS = ("这次", "本次", "暂时", "今天", "这一场", "这场", "这一站", "先按")
_ASSIGN_VERBS = ("指代", "是指", "指", "代表", "算作", "算", "改成", "理解为", "当作")

_SYSTEM_PROMPT = """你是长期记忆冲突判定器。给定用户当前这句话和若干条长期偏好，判断这句话是否明确给出了与某条偏好不同的临时说法。

只输出 JSON：{"exclude": [编号, ...]}，编号是本次要排除的长期偏好。

规则：
- 只有当前这句话明确给出同一实体、同一属性的不同取值时才排除（例如长期偏好「红牛」指代 Red Bull Racing，用户这次说「这次红牛指 Racing Bulls」）。
- 话题相关、提问、假设语气都不算。
- 不确定就输出 {"exclude": []}，不要推测。"""


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def _describe(record: dict) -> str:
    attribute = f"的{record['attribute']}" if record.get("attribute") else ""
    return f"「{record.get('entity')}」{attribute} = {record.get('value')}"


def rule_overridden(prompt: str, record: dict) -> bool:
    """规则判定：本次明确给出同一实体、同一属性的不同临时说法。

    四个条件同时成立才算：出现临时标记、提到该实体、出现赋值动词、且没提到原值。
    这样「这次红牛怎么样」这类提问不会被误判成改口。
    """
    if record.get("kind") != store.KIND_PREFERENCE:
        return False
    text = _norm(prompt)
    if not any(marker in text for marker in _TEMP_MARKERS):
        return False
    entity = _norm(record.get("entity"))
    if not entity or entity not in text:
        return False
    if not any(verb in text for verb in _ASSIGN_VERBS):
        return False
    value = _norm(record.get("value"))
    return bool(value) and value not in text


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


async def _ask_model(prompt: str, undecided: list[dict]) -> set[str]:
    """把规则没覆盖的偏好交给模型判断，返回要排除的记录 id。"""
    listing = "\n".join(f"{i}. {_describe(r)}" for i, r in enumerate(undecided, 1))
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
        logger.warning(f"临时指代判断失败，规则命中的排除仍生效，其余原样注入: {e}")
        return set()

    usage = getattr(response, "usage", None)
    if usage is not None:
        token_tracker.record(
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        )

    indices = [i for i in _parse_exclude(text) if 1 <= i <= len(undecided)]
    return {undecided[i - 1].get("id") for i in indices}


async def decide_excluded(prompt: str, records: list[dict]) -> set[str]:
    """返回本次要排除的记录 id。规则优先，模型只兜底规则没覆盖的偏好。"""
    excluded = {r.get("id") for r in records if rule_overridden(prompt, r)}
    if excluded:
        logger.info(f"规则判定本次临时指代，排除 {len(excluded)} 条长期偏好")

    undecided = [
        r for r in records
        if r.get("kind") == store.KIND_PREFERENCE and r.get("id") not in excluded
    ]
    if not undecided or not (prompt or "").strip():
        return excluded

    model_excluded = await _ask_model(prompt, undecided)
    if model_excluded:
        logger.info(f"模型判定本次临时指代，排除 {len(model_excluded)} 条长期偏好")
    return excluded | model_excluded


async def filter_overridden(prompt: str, records: list[dict]) -> list[dict]:
    """返回排除掉「被本次明确说法覆盖」的偏好后的记录。"""
    excluded = await decide_excluded(prompt, records)
    if not excluded:
        return records
    return [r for r in records if r.get("id") not in excluded]
