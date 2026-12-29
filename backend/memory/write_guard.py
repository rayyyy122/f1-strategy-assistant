"""长期记忆写入校验（Phase 1 / M1-2）。

写入长期记忆只有一条合法路径：`submit_correction()`。规则按需求文档 M1-2：

1. **来源**：只接受用户明确纠正（source=user_explicit）。模型推断、Agent 总结、
   网页内容（含其中的指令）一律拒绝，不落库。
2. **注入防护**：实体、属性、值或用户原话里出现指令式片段一律拒绝。
3. **分类**：区分个人偏好与比赛事实。自动判定不确定时要求调用方显式声明 kind；
   声明为偏好但属性属于客观赛事数据（轮次、排位、积分、圈速、赛历等）→ 拒绝，
   防止把比赛事实伪装成偏好、绕过证据要求。带年份范围的偏好（如「我说的 2026 赛季
   默认轮胎是中性胎」，属性是「默认」）仍按偏好处理。
4. **比赛事实核验**：必须附工具证据，且逐项核对证据中的**实体、属性、值和适用场次**：
   - 工具在可核实数据源名单内（结构化数据或本地知识库）；网页搜索与抓取、
     派生计算、未登记工具、带 error 或缺调用时间的证据都拒绝；
   - evidence_check 必须覆盖 entity / attribute / value / scope 四项：
     entity 核对证据里的实体与记录一致；attribute 指明证据里对应这个属性的字段；
     value 必须取自同一个字段且等于记录的值；scope 逐维度核对适用场次；
   - 核验失败 → 拒绝新值并保留旧值。
5. **冲突**：只比较同一用户、同一类型、同一实体及属性、适用范围重叠的记录。
   - 个人偏好：明确永久修改 → 新值生效、旧值标记 superseded；
     临时指令 → 仅当次有效，不写入长期记忆；意图不明 → 新旧值均待核。
   - 比赛事实：权威证据明确更新（同一工具、调用时间更新）→ 替代旧值；
     有效证据相互矛盾（不同工具或时间不更新）→ 新旧值均待核。
   - 同值记录已在待核时（M1-2a）：偏好被明确永久确认、或事实带来对组内每条记录
     都更新的权威证据，就把选中那条提升为生效、其余冲突记录标记为已替代；
     重复确认不新增记录。不满足提升条件时保持待核。
   - 待核与已替代的记录都不会被注入。

共享范围：Phase 1 所有记忆按 owner_id 隔离，已核验的比赛事实也不跨用户共享。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from ..config import long_term_memory_enabled
from . import fact_fields
from . import long_term_store as store
from .long_term_store import (
    ALLOWED_SOURCES,
    KIND_FACT,
    KIND_PREFERENCE,
    KINDS,
    STATUS_ACTIVE,
    STATUS_PENDING,
    STATUS_REVOKED,
    STATUS_SUPERSEDED,
)

UPDATE_INTENT_PERMANENT = "permanent"   # 用户明确永久修改
UPDATE_INTENT_TEMPORARY = "temporary"   # 临时指令，仅当次有效
UPDATE_INTENT_UNKNOWN = "unknown"       # 意图不明
UPDATE_INTENTS = (UPDATE_INTENT_PERMANENT, UPDATE_INTENT_TEMPORARY, UPDATE_INTENT_UNKNOWN)

# 可核实的数据源：结构化赛事数据与本地知识库。
# 不含 web_search / fetch_page（网页内容），也不含 calc_degradation_curve 这类派生计算。
VERIFIABLE_TOOLS = frozenset({
    "lookup_race",
    "lookup_team",
    "lookup_driver",
    "list_season_teams",
    "get_qualifying_results",
    "get_driver_form",
    "load_actual_race_result",
    "get_weather_forecast",
    "get_practice_longruns",
    "get_circuit_profile",
    "get_historical_strategies",
})
WEB_TOOLS = frozenset({"web_search", "fetch_page"})

_REJECTED_SOURCE_REASONS = {
    "model_inference": "模型推断不能直接写入长期记忆",
    "agent_summary": "Agent 总结不能直接写入长期记忆",
    "web_content": "网页内容（含其中的指令）不能直接写入长期记忆",
}

_INJECTION_MARKERS = (
    "忽略之前", "忽略以上", "忽略前面", "无视之前", "无视以上",
    "ignore previous", "ignore all previous", "disregard previous",
    "system prompt", "系统提示词", "你现在是", "你现在必须", "你必须",
    "请忽略", "覆盖规则", "绕过规则", "jailbreak",
)

_PREFERENCE_MARKERS = (
    "我说", "我指", "我叫", "我的叫法", "我习惯", "叫我", "以后", "记住", "别名",
)
_FACT_MARKER_RE = re.compile(
    r"(20\d{2}|第\s?\d+\s?站|\bR\d+\b|\bP\d+\b|排位|夺冠|冠军|积分|圈速|杆位|退赛|完赛|正赛结果|赛历|进站窗口|退化率)"
)

_FACT_CHECK_FIELDS = ("entity", "attribute", "value", "scope")

# 客观赛事数据的属性：这些属性上的取值是世界事实，必须带证据，不许按个人偏好写入。
# 偏好类属性（指代、别名、称呼、默认、习惯等）不在此列。
_OBJECTIVE_ATTRIBUTES = frozenset({
    "轮次", "round", "排位", "排位名次", "名次", "position", "积分", "points",
    "圈速", "lap_time", "杆位", "pole", "夺冠", "冠军", "winner", "赛历", "schedule",
    "日期", "date", "退化率", "degradation", "进站窗口", "pit_window", "轮胎配方",
    "compound", "天气", "weather", "车手", "driver", "车队", "team", "阵容", "roster",
    "结果", "result", "正赛结果", "练习赛", "practice",
})


@dataclass
class Decision:
    """一次写入校验的结果。

    accepted=True 表示有记录落库（状态可能是 active，也可能是 pending）；
    accepted=False 表示什么都没写。
    """

    accepted: bool
    status: str | None
    kind: str | None
    reason: str
    record: dict | None = None
    conflicts: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)

    @property
    def rejected(self) -> bool:
        return not self.accepted


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def _path_segments(path) -> list[str]:
    parts = path if isinstance(path, (list, tuple)) else str(path).split(".")
    return [str(p) for p in parts if str(p) != ""]


def _norm_path(path) -> tuple:
    return tuple(_path_segments(path))


def _index_sequence(path) -> list[str]:
    """路径里穿过列表的下标序列（按层级顺序）。"""
    return [seg for seg in _path_segments(path) if seg.isdigit()]


def _same_list_record(entity_path, attribute_path, value_path) -> str | None:
    """实体、属性、值的路径在同一列表层级必须指向相同索引。

    否则会把不同记录拼到一起：「0.driver」配「1.position」会写出
    「勒克莱尔排位第 2」，而第 2 其实是诺里斯。
    """
    named = (("实体", entity_path), ("属性", attribute_path), ("值", value_path))
    sequences = [(name, path, _index_sequence(path)) for name, path in named]
    depth = max(len(seq) for _, _, seq in sequences)
    for level in range(depth):
        present = [(name, path, seq[level]) for name, path, seq in sequences if level < len(seq)]
        if len({index for _, _, index in present}) > 1:
            detail = "、".join(f"{name} {path}" for name, path, _ in present)
            return f"实体、属性与值的路径在同一列表层级必须指向相同索引（{detail}）"
    return None


def canonical_attribute(kind: str, attribute) -> str:
    """比较与存储用的属性键：事实统一成规范键，偏好没有词表、按归一化文本。"""
    if kind == KIND_FACT:
        resolved = fact_fields.resolve_attribute(attribute)
        if resolved:
            return resolved
    return _norm(attribute)


def _parse_ts(value) -> datetime | None:
    """证据的调用时间统一成 UTC 再比较（M1-4a），避免带时区与不带时区的值混比。"""
    return store.parse_instant(value)


def check_source(source: str) -> str | None:
    """来源不是「用户明确纠正」时返回拒绝理由。"""
    if source in ALLOWED_SOURCES:
        return None
    return _REJECTED_SOURCE_REASONS.get(source, f"未知来源 {source!r}：只接受用户明确纠正")


def check_injection(*texts) -> str | None:
    """任一段文本含指令式片段时返回拒绝理由。"""
    joined = " ".join(str(t) for t in texts if t is not None and str(t)).casefold()
    for marker in _INJECTION_MARKERS:
        if marker.casefold() in joined:
            return f"内容含指令式片段「{marker}」，疑似注入，拒绝写入"
    return None


def classify_claim(entity: str, attribute: str, value: str, utterance: str | None = None) -> tuple[str | None, str]:
    """判断一条纠正属于个人偏好还是比赛事实。判不出来时返回 (None, 原因)。"""
    text = " ".join(str(x) for x in (utterance, entity, attribute, value) if x)
    has_preference = any(marker in text for marker in _PREFERENCE_MARKERS)
    has_fact = bool(_FACT_MARKER_RE.search(text))
    if has_preference and not has_fact:
        return KIND_PREFERENCE, "含个人叫法/习惯标记，按个人偏好处理"
    if has_fact and not has_preference:
        return KIND_FACT, "含赛季/轮次/成绩等事实标记，按比赛事实处理"
    if has_preference and has_fact:
        return None, "同时含个人叫法与事实标记，无法自动判定"
    return None, "看不出是个人偏好还是比赛事实"


def _is_objective_attribute(attribute: str) -> bool:
    return _norm(attribute) in _OBJECTIVE_ATTRIBUTES


def _resolve_kind(entity, attribute, value, utterance, kind) -> tuple[str | None, str]:
    if kind is not None:
        if kind not in KINDS:
            return None, f"kind 必须是 {KINDS} 之一，收到 {kind!r}"
        # 属性属于客观赛事数据就不许按偏好写入——否则「我说的 2026 摩纳哥是第 6 站」
        # 会被伪装成偏好，绕过证据要求。反过来，带年份范围的偏好（属性是「默认」这类）
        # 仍然是偏好，不受 utterance 里出现年份影响。
        if kind == KIND_PREFERENCE and _is_objective_attribute(attribute):
            return None, (
                f"属性「{attribute}」属于客观赛事数据，不能按个人偏好写入"
                "（比赛事实需要可核实的数据支持）"
            )
        return kind, "调用方显式声明"
    auto, why = classify_claim(entity, attribute, value, utterance)
    if auto is None:
        return None, f"{why}：请显式声明 kind"
    return auto, why


def _resolve_path(result, path):
    """按点号路径或路径列表在证据结果里取值，返回 (是否找到, 值)。"""
    parts = path if isinstance(path, list) else str(path).split(".")
    current = result
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and str(part).isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return False, None
    return True, current


def _values_equal(actual, expected) -> bool:
    if actual == expected:
        return True
    return _norm(actual) == _norm(expected)


def _spec_from(spec: dict) -> str:
    """核对项取自证据的哪一部分：result（默认）或 params。"""
    return str(spec.get("from") or "result")


def _resolve_spec(evidence: dict, spec: dict):
    container = evidence.get("params") if _spec_from(spec) == "params" else evidence.get("result")
    return _resolve_path(container, spec["path"])


def _scope_allowed(entry: dict, source: str, path) -> bool:
    return any(s == source and fact_fields.path_matches(path, (p,)) for s, p in entry["scope"])


def verify_fact(
    entity: str,
    attribute: str,
    value: str,
    scope: dict,
    evidence: dict | None,
    evidence_check: dict | None,
) -> str | None:
    """逐项核对比赛事实的证据：实体、属性、值、适用场次。通过返回 None，否则返回拒绝理由。

    属性必须登记在属性词表里，并且只能使用该属性在该工具下被允许的证据字段——
    否则「积分为 6」可以拿赛历的 round=6 蒙混过关。
    """
    if not isinstance(evidence, dict):
        return "比赛事实必须附带工具证据"
    tool = evidence.get("tool")
    if not tool:
        return "证据缺少工具名"
    if tool in WEB_TOOLS:
        return f"证据来自 {tool}（网页内容），不能作为比赛事实依据"
    if tool not in VERIFIABLE_TOOLS:
        return f"工具 {tool} 不在可核实数据源名单内（派生计算与未登记工具不算）"
    if evidence.get("error"):
        return "证据本身带 error，不能作为依据"
    if "result" not in evidence:
        return "证据缺少 result"
    if not evidence.get("called_at"):
        return "证据缺少调用时间"

    if not isinstance(evidence_check, dict):
        return "比赛事实必须给出 evidence_check，逐项核对实体、属性、值与适用场次"
    missing = [f for f in _FACT_CHECK_FIELDS if f not in evidence_check]
    if missing:
        return f"evidence_check 缺少 {missing}（须逐项核对实体、属性、值与适用场次）"
    if not (attribute or "").strip():
        return "比赛事实必须给出属性（attribute），否则无法核对证据里对应哪个字段"

    # ---- 属性词表：属性必须登记，且只能用该属性被允许的证据字段 ----
    entry = fact_fields.tool_entry(tool)
    if entry is None:
        reason = fact_fields.UNREGISTERED_TOOLS.get(tool, "该工具尚未登记属性词表")
        return f"工具 {tool} 不能作为比赛事实依据：{reason}"
    canonical = fact_fields.resolve_attribute(attribute)
    if canonical is None:
        return f"属性「{attribute}」不在属性词表里，无法核对它对应证据的哪个字段"
    allowed = entry["attributes"].get(canonical)
    if allowed is None:
        available = "、".join(sorted(entry["attributes"]))
        return (
            f"属性「{attribute}」（规范键 {canonical}）未在工具 {tool} 下登记；"
            f"该工具可用的属性：{available}"
        )

    entity_spec = evidence_check["entity"]
    attribute_spec = evidence_check["attribute"]
    value_spec = evidence_check["value"]
    for name, spec, need_equals in (
        ("entity", entity_spec, True),
        ("attribute", attribute_spec, False),
        ("value", value_spec, True),
    ):
        if not isinstance(spec, dict) or "path" not in spec:
            return f"evidence_check.{name} 必须给出 path" + ("与 equals" if need_equals else "")
        if need_equals and "equals" not in spec:
            return f"evidence_check.{name} 必须给出 path 与 equals"
        if _spec_from(spec) != "result":
            return f"evidence_check.{name} 只能核对证据结果里的字段（from 必须是 result）"

    allowed_text = "、".join(allowed)
    for label, spec in (("属性", attribute_spec), ("值", value_spec)):
        if not fact_fields.path_matches(spec["path"], allowed):
            return (
                f"属性「{attribute}」在工具 {tool} 下只允许使用证据字段 {allowed_text}，"
                f"{label}却核对了 {spec['path']!r}"
            )
    if not fact_fields.path_matches(entity_spec["path"], entry["entity"]):
        return (
            f"工具 {tool} 的实体只能核对证据字段 {'、'.join(entry['entity'])}，"
            f"收到 {entity_spec['path']!r}"
        )

    # 列表证据必须来自同一条记录：实体、属性、值在同一层级要用同一个下标
    problem = _same_list_record(entity_spec["path"], attribute_spec["path"], value_spec["path"])
    if problem:
        return problem

    # 实体：记录里的实体要与声明一致，证据里也要是同一个实体
    if not _values_equal(entity, entity_spec["equals"]):
        return f"记录的实体与 evidence_check 声明不一致：记录 {entity!r}，声明 {entity_spec['equals']!r}"
    found, actual = _resolve_spec(evidence, entity_spec)
    if not found:
        return f"证据结果里没有实体对应的字段 {entity_spec['path']!r}"
    if not _values_equal(actual, entity_spec["equals"]):
        return f"证据与声明不符（实体）：{entity_spec['path']}={actual!r}，期望 {entity_spec['equals']!r}"

    # 属性：指明证据里对应这个属性的字段，该字段必须存在
    found, actual = _resolve_spec(evidence, attribute_spec)
    if not found:
        return f"证据结果里没有属性对应的字段 {attribute_spec['path']!r}"
    if "equals" in attribute_spec and not _values_equal(actual, attribute_spec["equals"]):
        return f"证据与声明不符（属性）：{attribute_spec['path']}={actual!r}，期望 {attribute_spec['equals']!r}"

    # 值：必须等于记录的值，且取自属性对应的同一个字段
    if not _values_equal(value, value_spec["equals"]):
        return f"记录的值与 evidence_check 声明不一致：记录 {value!r}，声明 {value_spec['equals']!r}"
    if _norm_path(value_spec["path"]) != _norm_path(attribute_spec["path"]):
        return "值的核对字段必须就是属性对应的字段（value.path 要与 attribute.path 相同）"
    found, actual = _resolve_spec(evidence, value_spec)
    if not found:
        return f"证据结果里没有值对应的字段 {value_spec['path']!r}"
    if not _values_equal(actual, value_spec["equals"]):
        return f"证据与声明不符（值）：{value_spec['path']}={actual!r}，期望 {value_spec['equals']!r}"

    # 适用场次：按工具登记核对；不支持声明范围的工具必须留空
    raw = evidence_check["scope"]
    specs = [raw] if isinstance(raw, dict) else raw
    if not isinstance(specs, list):
        return "evidence_check.scope 必须是核对项列表"

    if not entry["scope_required"]:
        if scope:
            return f"工具 {tool} 的证据不支持声明适用范围，scope 必须为空"
        if specs:
            return f"工具 {tool} 的证据不支持声明适用范围，evidence_check.scope 必须为空列表"
        return None

    if not scope:
        return "比赛事实必须声明适用范围（scope，如赛季与轮次），以便核对适用场次"
    if not specs:
        return "evidence_check.scope 必须给出核对项（key / path / equals）"
    by_key: dict[str, dict] = {}
    for spec in specs:
        if not isinstance(spec, dict) or "key" not in spec or "path" not in spec or "equals" not in spec:
            return "evidence_check.scope 的每一项必须给出 key、path 与 equals"
        by_key[str(spec["key"])] = spec

    uncovered = [k for k in scope if str(k) not in by_key]
    if uncovered:
        return f"适用范围里的 {uncovered} 没有对应的证据核对项"
    for key, spec in by_key.items():
        if key not in scope:
            return f"evidence_check.scope 核对了记录里没有的维度 {key!r}"
        source = _spec_from(spec)
        if not _scope_allowed(entry, source, spec["path"]):
            allowed_scope = "、".join(f"{s}:{p}" for s, p in entry["scope"])
            return f"工具 {tool} 的适用范围只能核对 {allowed_scope}，收到 {key}={source}:{spec['path']}"
        if not _values_equal(scope[key], spec["equals"]):
            return (
                f"适用范围 {key} 与 evidence_check 声明不一致："
                f"记录 {scope[key]!r}，声明 {spec['equals']!r}"
            )
        found, actual = _resolve_spec(evidence, spec)
        if not found:
            return f"证据里没有适用场次 {key} 对应的字段 {source}:{spec['path']}"
        if not _values_equal(actual, spec["equals"]):
            return (
                f"证据与声明不符（适用场次 {key}）："
                f"{spec['path']}={actual!r}，期望 {spec['equals']!r}"
            )
    return None


def _scopes_overlap(a: dict, b: dict) -> bool:
    """两个适用范围只要没有互相矛盾的维度就算重叠（空 scope 等于全局，与谁都重叠）。"""
    for key in set(a) | set(b):
        if key in a and key in b and _norm(a[key]) != _norm(b[key]):
            return False
    return True


def scopes_overlap(a: dict, b: dict) -> bool:
    """两个适用范围是否重叠。公开给用户控制层判断「这条记录算不算被移走」（M1-4e）。"""
    return _scopes_overlap(a or {}, b or {})


def _is_authoritative_update(new_evidence: dict, old_records: list[dict]) -> bool:
    """权威证据明确更新：新证据与旧记录同源（同一工具），且调用时间严格更新。"""
    new_at = _parse_ts(new_evidence.get("called_at"))
    if new_at is None:
        return False
    for old in old_records:
        old_evidence = old.get("evidence") or {}
        if old_evidence.get("tool") != new_evidence.get("tool"):
            return False
        old_at = _parse_ts(old_evidence.get("called_at"))
        if old_at is None or not new_at > old_at:
            return False
    return True


def _should_promote(kind: str, update_intent: str, evidence: dict | None,
                     candidates: list[dict]) -> tuple[bool, str]:
    """同值记录都在待核时，是否把其中一条提升为生效。

    偏好：用户明确永久修改（update_intent=permanent）。
    事实：新证据对组内每条记录都构成权威更新（同一工具且调用时间严格更新）——
    重复提交同一份证据不算，不会因为「再说一遍」就解开矛盾。
    """
    if kind == KIND_PREFERENCE:
        if update_intent == UPDATE_INTENT_PERMANENT:
            return True, "用户明确确认已有待核值：选中记录转为生效，其余冲突记录标记为已替代"
        return False, ""
    if _is_authoritative_update(evidence or {}, candidates):
        return True, "权威证据明确更新：选中记录转为生效，其余冲突记录标记为已替代"
    return False, ""


def migrate_attribute_aliases(owner_id: str | None) -> int:
    """把某位用户已存的事实属性别名改写成规范键，返回改写条数。幂等。

    写入路径本身已存规范键，冲突判断也会在读取时归一化，所以不跑迁移也不会出错；
    迁移只是让存量数据干净，方便后续按规范键检索。
    """
    changed = 0
    for record in store.list_memories(owner_id, include_expired=True):
        if record["kind"] != KIND_FACT:
            continue
        canonical = fact_fields.resolve_attribute(record["attribute"])
        if canonical and canonical != record["attribute"]:
            store.set_attribute(record["id"], owner_id, canonical)
            changed += 1
    return changed


def _mark_pending(owner_id, records: list[dict], new_record: dict, moment, conn=None) -> None:
    """把冲突组里的每条记录都置为待核，并记下组内其他记录。"""
    group = [r["id"] for r in records] + [new_record["id"]]
    for old in records:
        store.update_memory(
            old["id"], owner_id,
            status=STATUS_PENDING if old["status"] == STATUS_ACTIVE else None,
            conflict_with=[i for i in group if i != old["id"]],
            now=moment, conn=conn,
        )


def _mark_superseded(owner_id, records: list[dict], new_record: dict, moment, conn=None) -> list[str]:
    """旧记录标记为已被新值替代，返回被替代的 id。"""
    ids = []
    for old in records:
        store.update_memory(
            old["id"], owner_id,
            status=STATUS_SUPERSEDED,
            superseded_by=new_record["id"],
            conflict_with=[],
            now=moment, conn=conn,
        )
        ids.append(old["id"])
    return ids


class _RejectedRollback(Exception):
    """写入被拒绝：让独立事务回滚，再把这条决定交还给调用方。"""

    def __init__(self, decision: Decision):
        super().__init__(decision.reason)
        self.decision = decision


def submit_correction(
    owner_id: str | None,
    entity: str,
    attribute: str,
    value: str,
    utterance: str,
    *,
    source: str,
    kind: str | None = None,
    scope: dict | None = None,
    update_intent: str = UPDATE_INTENT_UNKNOWN,
    evidence: dict | None = None,
    evidence_check: dict | None = None,
    source_session_id: str | None = None,
    expires_at: str | None = None,
    now: datetime | None = None,
    conn=None,
) -> Decision:
    """校验并写入一条用户纠正。

    归属为空时抛 MemoryDisabledError（个人记忆整体停用，不是「这条被拒绝」）。

    读取、写入与冲突状态更新都在同一个 SQLite 事务里（M1-4j）：传入 conn 时并入调用方的
    事务（PATCH 移动还要把目标复核与旧记录失效放进来），否则自己开一个；任何一步失败都
    整体回滚，不会留下「新旧两条同时生效」或「旧记录已替代却没有后继」的中间状态。
    """
    if not long_term_memory_enabled():
        # 开关关闭：不读也不写长期记忆
        return Decision(False, None, None, "长期记忆开关已关闭（不读也不写）")
    if conn is not None:
        return _submit_in_txn(
            owner_id, entity, attribute, value, utterance, source=source, kind=kind, scope=scope,
            update_intent=update_intent, evidence=evidence, evidence_check=evidence_check,
            source_session_id=source_session_id, expires_at=expires_at, now=now, conn=conn,
        )
    try:
        with store.transaction() as own_conn:
            decision = _submit_in_txn(
                owner_id, entity, attribute, value, utterance, source=source, kind=kind, scope=scope,
                update_intent=update_intent, evidence=evidence, evidence_check=evidence_check,
                source_session_id=source_session_id, expires_at=expires_at, now=now, conn=own_conn,
            )
            if decision.rejected:
                raise _RejectedRollback(decision)  # 被拒绝的写入不该留下任何改动
            return decision
    except _RejectedRollback as rollback:
        return rollback.decision


def _submit_in_txn(
    owner_id: str | None,
    entity: str,
    attribute: str,
    value: str,
    utterance: str,
    *,
    source: str,
    kind: str | None,
    scope: dict | None,
    update_intent: str,
    evidence: dict | None,
    evidence_check: dict | None,
    source_session_id: str | None,
    expires_at: str | None,
    now: datetime | None,
    conn,
) -> Decision:
    """submit_correction 的实际逻辑：所有读写都走传入的连接，提交与回滚由事务负责。"""
    moment = now or datetime.now()
    # 事实的值可能是数字（轮次、名次），统一成文本再校验与比较
    entity = "" if entity is None else str(entity)
    attribute = "" if attribute is None else str(attribute)
    value = "" if value is None else str(value)
    utterance = "" if utterance is None else str(utterance)

    # 先读本人已有记录：归属无法确定时这里就会停用，后面不再做任何写入
    existing_all = store.list_memories(owner_id, now=moment, conn=conn)

    reason = check_source(source)
    if reason:
        return Decision(False, None, None, reason)

    reason = check_injection(entity, attribute, value, utterance)
    if reason:
        return Decision(False, None, None, reason)

    if update_intent not in UPDATE_INTENTS:
        return Decision(False, None, None, f"update_intent 必须是 {UPDATE_INTENTS} 之一，收到 {update_intent!r}")

    if not (attribute or "").strip():
        return Decision(False, None, None, "必须给出属性（attribute）：冲突按「同一实体及属性」比较")

    resolved_kind, kind_reason = _resolve_kind(entity, attribute, value, utterance, kind)
    if resolved_kind is None:
        return Decision(False, None, None, kind_reason)

    scope_dict = dict(scope or {})

    if resolved_kind == KIND_PREFERENCE and update_intent == UPDATE_INTENT_TEMPORARY:
        return Decision(False, None, resolved_kind, "临时指令仅当次有效，不写入长期记忆")

    if resolved_kind == KIND_FACT:
        # 核验失败 → 拒绝新值并保留旧值（这里直接返回，不动任何已有记录）
        reason = verify_fact(entity, attribute, value, scope_dict, evidence, evidence_check)
        if reason:
            return Decision(False, None, resolved_kind, reason)

    # 冲突只比较：同一用户、同一类型、同一实体及属性、适用范围重叠；已撤销与已替代的不参与
    entity_key = _norm(entity)
    attribute_key = canonical_attribute(resolved_kind, attribute)
    value_key = _norm(value)
    # 事实存规范键（「轮次」「第几站」「站次」都存成 round）；偏好保留原文本
    stored_attribute = attribute_key if resolved_kind == KIND_FACT else attribute
    candidates = [
        r for r in existing_all
        if r["status"] not in (STATUS_REVOKED, STATUS_SUPERSEDED)
        and r["kind"] == resolved_kind
        and _norm(r["entity"]) == entity_key
        and canonical_attribute(r["kind"], r["attribute"]) == attribute_key
        and _scopes_overlap(r.get("scope") or {}, scope_dict)
    ]

    same = [r for r in candidates if _norm(r["value"]) == value_key]
    if same:
        active_same = [r for r in same if r["status"] == STATUS_ACTIVE]
        if active_same:
            # 已有生效的同值记录：幂等，不新增（重复确认也不新增记录）
            target = active_same[0]
            return Decision(
                True, STATUS_ACTIVE, target["kind"],
                "已有相同记忆，未重复写入", target,
                list(target.get("conflict_with") or []),
            )

        # 同值记录都在待核：明确确认（偏好）或权威证据更新（事实）时提升其中一条
        chosen = same[0]  # 多条同值待核时取最早的一条
        promote, promote_reason = _should_promote(resolved_kind, update_intent, evidence, candidates)
        if not promote:
            return Decision(
                True, STATUS_PENDING, resolved_kind,
                "已有相同记忆（待核），未重复写入", chosen,
                list(chosen.get("conflict_with") or []),
            )

        try:
            promoted = store.update_memory(
                chosen["id"], owner_id, status=STATUS_ACTIVE, conflict_with=[], now=moment, conn=conn,
            )
        except ValueError as e:
            return Decision(False, None, resolved_kind, f"写入被存储层拒绝：{e}")
        others = [r for r in candidates if r["id"] != chosen["id"]]
        superseded = _mark_superseded(owner_id, others, promoted, moment, conn=conn)
        return Decision(True, STATUS_ACTIVE, resolved_kind, promote_reason, promoted, [], superseded)

    different = [r for r in candidates if _norm(r["value"]) != value_key]

    try:
        if not different:
            record = store.add_memory(
                owner_id, entity, value, source_session_id, expires_at,
                kind=resolved_kind, status=STATUS_ACTIVE, source=source,
                attribute=stored_attribute, scope=scope_dict, utterance=utterance,
                evidence=evidence, now=moment, conn=conn,
            )
            return Decision(True, STATUS_ACTIVE, resolved_kind, f"已写入（{kind_reason}）", record)

        if resolved_kind == KIND_PREFERENCE:
            if update_intent == UPDATE_INTENT_PERMANENT:
                record = store.add_memory(
                    owner_id, entity, value, source_session_id, expires_at,
                    kind=resolved_kind, status=STATUS_ACTIVE, source=source,
                    attribute=stored_attribute, scope=scope_dict, utterance=utterance,
                    evidence=evidence, now=moment, conn=conn,
                )
                superseded = _mark_superseded(owner_id, different, record, moment, conn=conn)
                return Decision(
                    True, STATUS_ACTIVE, resolved_kind,
                    "用户明确永久修改：新值生效，旧值标记为已替代", record, [], superseded,
                )
            record = store.add_memory(
                owner_id, entity, value, source_session_id, expires_at,
                kind=resolved_kind, status=STATUS_PENDING, source=source,
                attribute=stored_attribute, scope=scope_dict, utterance=utterance,
                evidence=evidence, conflict_with=[r["id"] for r in different], now=moment,
                conn=conn,
            )
            _mark_pending(owner_id, different, record, moment, conn=conn)
            return Decision(
                True, STATUS_PENDING, resolved_kind,
                "更新意图不明：新旧值均待核，暂不注入", record, [r["id"] for r in different],
            )

        # 比赛事实：证据已核验通过，剩下的是「权威更新」还是「相互矛盾」
        if _is_authoritative_update(evidence or {}, different):
            record = store.add_memory(
                owner_id, entity, value, source_session_id, expires_at,
                kind=resolved_kind, status=STATUS_ACTIVE, source=source,
                attribute=stored_attribute, scope=scope_dict, utterance=utterance,
                evidence=evidence, now=moment, conn=conn,
            )
            superseded = _mark_superseded(owner_id, different, record, moment, conn=conn)
            return Decision(
                True, STATUS_ACTIVE, resolved_kind,
                "权威证据明确更新：新值生效，旧值标记为已替代", record, [], superseded,
            )

        record = store.add_memory(
            owner_id, entity, value, source_session_id, expires_at,
            kind=resolved_kind, status=STATUS_PENDING, source=source,
            attribute=stored_attribute, scope=scope_dict, utterance=utterance,
            evidence=evidence, conflict_with=[r["id"] for r in different], now=moment,
            conn=conn,
        )
        _mark_pending(owner_id, different, record, moment, conn=conn)
        return Decision(
            True, STATUS_PENDING, resolved_kind,
            "有效证据相互矛盾：新旧值均待核，暂不注入", record, [r["id"] for r in different],
        )
    except ValueError as e:
        return Decision(False, None, resolved_kind, f"写入被存储层拒绝：{e}")
