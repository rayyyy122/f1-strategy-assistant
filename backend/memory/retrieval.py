"""长期记忆检索与注入文本（Phase 1 / M1-3，含 M1-3a / M1-3b / M1-3e）。

按用户、实体、赛季和有效期筛选可注入的记忆，并渲染成带来源、日期、适用范围与
核验证据的注入块。硬规则：

- 开关关闭、归属不明、问候与跑题时不碰存储（不读不写）；
- 只注入「生效且未过期」的记录，待核、已替代、已撤销一律不注入；
- 赛季/轮次不明而同一实体属性下有多个不同值时，整组不注入，并在块里提示先确认范围；
- 独立快问只用当前这句话匹配实体，不因历史提及而注入无关记忆；只有追问沿用历史；
- 来源会话已删除、清理任务还在排队的记录不注入，也不出现在澄清提示里；
  清理状态无法确认时本次整体不注入（M1-4i）；
- 检索失败时记警告并返回空结果，让原有分析继续。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from ..config import long_term_memory_enabled, memory_max_records, memory_max_tokens
from . import long_term_store as store
from .write_guard import canonical_attribute

logger = logging.getLogger(__name__)

_HEADER = "## 用户长期记忆（用户此前明确纠正；当前对话中的明确说法优先）"

# 与长期记忆无关的模式：直接跳过检索
SKIP_MODES = ("greeting", "off_topic")
# 只有追问沿用历史里的实体；独立快问不因历史提及而注入无关记忆
HISTORY_MODES = ("follow_up",)

# 提示里用的范围维度中文名
_DIM_LABELS = {"season": "赛季", "round": "轮次"}


@dataclass
class RetrievalResult:
    """检索结果：可注入的记录 + 需要 Agent 追问的说明。"""

    records: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def estimate_tokens(text: str) -> int:
    """粗略估算 token：中日韩字符按 1 个算，其余按 4 个字符 1 个算。"""
    raw = str(text or "")
    cjk = len(re.findall(r"[\u4e00-\u9fff]", raw))
    rest = len(raw) - cjk
    return cjk + (rest + 3) // 4


def scope_text(scope: dict | None) -> str:
    """适用范围的展示文本，如「2026 R6」；空范围返回空串。"""
    scope = scope or {}
    if not scope:
        return ""
    parts = []
    if "season" in scope:
        parts.append(str(scope["season"]))
    if "round" in scope:
        parts.append(f"R{scope['round']}")
    parts += [f"{k}={v}" for k, v in scope.items() if k not in ("season", "round")]
    return " ".join(parts)


def _evidence_text(record: dict) -> str:
    """事实的核验证据：工具名、数据来源、核验时间。缺失标未知，不用写入时间顶替。"""
    evidence = record.get("evidence") or {}
    tool = evidence.get("tool") or "未知"
    source = evidence.get("source") or "未知"
    called_at = str(evidence.get("called_at") or "未知")
    return f"证据 {tool}（{source}），核验 {called_at}"


def _line(record: dict) -> str:
    kind = "个人偏好" if record.get("kind") == store.KIND_PREFERENCE else "比赛事实"
    attribute = f"的{record['attribute']}" if record.get("attribute") else ""
    source = record.get("source_session_id") or "未知会话"
    date = (record.get("created_at") or "")[:10] or "未知"
    parts = [f"- 「{record.get('entity')}」{attribute} = {record.get('value')}（{kind}，来源会话 {source}，{date}"]
    if record.get("kind") == store.KIND_FACT:
        parts.append("，" + _evidence_text(record))
    scope = scope_text(record.get("scope"))
    if scope:
        parts.append(f"，适用范围 {scope}")
    parts.append("）")
    return "".join(parts)


def render_memory_block(result) -> str:
    """渲染注入块；没有记录也没有提示时返回空串。"""
    if isinstance(result, RetrievalResult):
        records, notes = result.records, result.notes
    else:
        records, notes = list(result or []), []
    lines = [_line(r) for r in records] + list(notes)
    if not lines:
        return ""
    return _HEADER + "\n" + "\n".join(lines)


def _scope_matches(scope: dict, season, round_num) -> bool:
    """记录声明了赛季/轮次、而当前上下文明确不同时不注入；上下文未知时不过滤。"""
    for key, expected in (("season", season), ("round", round_num)):
        if key in scope and expected is not None and _norm(scope[key]) != _norm(expected):
            return False
    return True


def _split_conflicts(records: list[dict]) -> tuple[list[dict], list[str]]:
    """同一（种类、实体、属性）下出现多个不同值 → 整组不注入，并提示先确认适用范围。"""
    groups: dict[tuple, list[dict]] = {}
    for record in records:
        key = (
            record.get("kind"),
            _norm(record.get("entity")),
            canonical_attribute(record.get("kind"), record.get("attribute")),
        )
        groups.setdefault(key, []).append(record)

    kept: list[dict] = []
    notes: list[str] = []
    for group in groups.values():
        if len({_norm(r.get("value")) for r in group}) > 1:
            attribute = f"的{group[0].get('attribute')}" if group[0].get("attribute") else ""
            scopes = sorted({scope_text(r.get("scope")) or "未限定范围" for r in group})
            dims = sorted({str(k) for r in group for k in (r.get("scope") or {})})
            dim_text = "、".join(_DIM_LABELS.get(d, d) for d in dims) if dims else "适用范围"
            # 提示只说「哪个实体、哪个属性、需要确认哪种范围」，绝不列出任何冲突值，
            # 否则等于把 M1-3a 要挡住的值从后门放回上下文（M1-3g）
            notes.append(
                f"- 「{group[0].get('entity')}」{attribute}在多个适用范围下有不同说法"
                f"（涉及 {'、'.join(scopes)}），未注入；请先确认{dim_text}再继续。"
            )
            continue
        kept.extend(group)
    return kept, notes


def retrieve(owner_id, text, *, mode=None, history=None, season=None, round_num=None,
             now=None) -> RetrievalResult:
    """按用户、实体、赛季与有效期筛选可注入的记忆。

    text：当前 prompt（可拼上已确认的车队/车手/赛事名），用来判断提到了哪些实体。
    mode：路由模式，决定是否跳过检索、是否沿用历史。
    """
    if not long_term_memory_enabled():
        return RetrievalResult()
    if mode in SKIP_MODES:
        return RetrievalResult()
    if not (owner_id or "").strip():
        return RetrievalResult()  # 归属不明：个人记忆停用，不读存储

    try:
        # 恢复检索前先完成排队中的清理（M1-4c），避免注入已随会话删除的记录
        store.run_cleanup_tasks(owner_id, now=now)
    except Exception as e:  # noqa: BLE001
        # 清理状态无法确认：本次不注入任何长期记忆，原有分析继续（M1-4i）
        logger.warning(f"长期记忆清理状态无法确认，本次不注入记忆，继续原有分析: {e}")
        return RetrievalResult()

    try:
        records = store.list_injectable(owner_id, now=now)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"长期记忆检索失败，继续原有分析: {e}")
        return RetrievalResult()

    try:
        queued_sessions = {task["session_id"] for task in store.list_cleanup_tasks(owner_id)}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"长期记忆清理队列读不到，本次不注入记忆，继续原有分析: {e}")
        return RetrievalResult()
    if queued_sessions:
        # 来源会话已删除、清理还在排队的记录：不进注入块，也不进澄清提示（M1-4i）
        kept = [r for r in records if r.get("source_session_id") not in queued_sessions]
        if len(kept) != len(records):
            logger.info(f"有 {len(records) - len(kept)} 条记忆来自待清理的会话，本次不注入")
        records = kept

    parts = [str(text or "")]
    if mode in HISTORY_MODES:
        parts += [str(m.get("content", "")) for m in (history or []) if m.get("role") == "user"]
    haystack = _norm(" ".join(parts))

    matched = [
        r for r in records
        if _norm(r.get("entity")) and _norm(r.get("entity")) in haystack
        and _scope_matches(r.get("scope") or {}, season, round_num)
    ]
    matched.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""), reverse=True)
    kept, notes = _split_conflicts(matched)

    return _fit_budget(kept, notes, memory_max_tokens(), memory_max_records())


def _fit_budget(records: list[dict], notes: list[str], budget: int, limit: int) -> RetrievalResult:
    """按最终文本（含标题、换行、证据与提示）卡预算，超了就整条丢弃。

    先丢普通记录（保留追问提示），再丢提示；连标题加一条有效内容都放不下时返回空结果。
    """
    records = list(records)[:limit]
    notes = list(notes)
    while True:
        text = render_memory_block(RetrievalResult(records=records, notes=notes))
        if not text or estimate_tokens(text) <= budget:
            return RetrievalResult(records=records, notes=notes)
        if records:
            records.pop()  # 最旧的先丢（已按写入时间倒序）
        elif notes:
            notes.pop()
        else:
            return RetrievalResult()
