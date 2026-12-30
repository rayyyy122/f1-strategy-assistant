"""聊天里的明确纠正 → 长期记忆写入（Phase 1 / M1-4f）。

规则优先，模型兜底：

- **规则**只认「别名叫法」这类纠正（实体 + 指代类动词 + 值），并识别
  永久 / 临时 / 意图不明；
- 规则判不出来（复杂表达、比赛事实）时，才让模型抽取结构化字段；
- 意图：永久 → 交给写入校验；临时 → 不落库；不明 → 先澄清。

M1-4h：明确拒绝保存的话（「不要记住…」「别记…」「取消保存」）规则和模型都不碰；
不带问号的普通提问（「这次红牛打算几停」「这次红牛指的是哪支车队」）不进纠正识别；
实体抽取去掉「以后我说的」「2026 年」这类前缀，肯定例存成「红牛」。

M1-5b：本轮明确指定的临时指代（「这次红牛指 Racing Bulls」）单独抽出来给 Agent 当指令——
检索侧排除冲突的长期偏好后，真实模型仍会按通常叫法作答并反过来纠正用户。
只用规则、只读当前这句话，不调模型、不读写长期记忆。

只做识别，不写库；写入仍走 write_guard.submit_correction。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

from ..config import LLM_MODEL
from ..harness.logger import token_tracker
from ..harness.retry import retry_async
from ..llm_client import get_client

logger = logging.getLogger(__name__)

PERMANENT = "permanent"
TEMPORARY = "temporary"
UNKNOWN = "unknown"

_PERMANENT_MARKERS = ("以后", "一直", "永久", "记住", "默认", "从此")
_TEMP_MARKERS = ("这次", "本次", "暂时", "今天", "这一场", "这场", "先按")
_QUESTION_MARKERS = (
    "？", "?", "吗", "谁", "什么", "怎么", "如何", "为什么",
    # 不带问号的疑问句（M1-4h）：哪支车队、几停、多少圈、是否……
    "哪", "几", "多少", "是否", "能不能", "可不可以", "有没有", "多久", "何时", "什么时候",
)
_ANALYSIS_MARKERS = ("分析", "复盘", "介绍", "预测", "对比", "查一下", "帮我看", "看看")

# 长前缀在前：否则「以后我说」会先命中，把「以后我说的红牛」截成「的红牛」（M1-4h）
_ENTITY_PREFIXES = tuple(sorted((
    "以后我说", "以后我说的", "以后", "我说", "我说的", "我指", "请记住", "帮我记住",
    "记住", "默认", "这次", "本次", "暂时", "今天", "这一场", "这场", "先按",
), key=len, reverse=True))

# 实体前面常带的范围词与虚词；范围本身由 _scope_of 单独抽取
_LEADING_SCOPE_RE = re.compile(r"^(?:(?:19|20)\d{2}\s*(?:年|赛季)?\s*|第\s*\d+\s*站\s*|[rR]\d+\s*)+")
_LEADING_FILLERS = ("把", "将", "关于", "至于")

# 明确拒绝保存（M1-4h / M1-4n）：否定词 + 记忆动词，或直接要求忘掉 / 删除 / 作废。
# 否定词和动词之间允许夹着「永久 / 长期 / 一直」这类修饰词（M1-4n：「不要永久记住」
# 「不要长期保存」），并补上「不想 / 不打算 / 千万别」与「不要这样（理解）」。
# 「特别记住」「识别记录」里的「别」不是否定，所以对「别」排除了常见组词的前一个字；
# 「别忘记记住」是要求记住，所以「忘记」前面有「别 / 不要」时不算拒绝。
_NEGATION = (
    r"(?:不要|不需要|不用|无需|不想|不打算|没打算|并不|千万别|甭|不许|禁止|没有|"
    r"(?<![特识区分告差性别级类个])别|没|不)"
)
_NEGATION_GAP = (
    r"(?:\s*(?:再|去|帮我|给我|替我|把它|把这条|把这条记忆|把这条记录|永久|长期|一直|永远|"
    r"暂时|先|马上|都|自动|这样|这么|那样|那么)\s*)*"
)
_MEMORY_VERB = r"(?:记住|记下|记录|记|保存|存入|存下|存|写入|留着|留)"
_REFUSAL_RE = re.compile(
    _NEGATION + _NEGATION_GAP + _MEMORY_VERB
    # 「以后不要这样」「不要这样理解」：否定 + 指代词，到分句结束为止
    + r"|(?:不要|别|不用|不需要|不想|甭|不许)\s*(?:再|都|一直|永远|永久|长期)?\s*"
    + r"(?:这样|这么|那样|那么)\s*(?:理解|处理|叫|称呼|指|算|认为)?(?=[，。；,;、！!？?\s]|$)"
    + r"|(?:(?<!别)(?<!不要)忘记|忘掉|删掉|删除|撤销|取消|作废|不算数)\s*"
    + r"(?:这条|这个|那条|之前那条|记忆|记录|偏好|它)?"
)

# 实体与值都允许含空格（英文名如 Red Bull Racing），只在标点处截断。
# 单字动词要防组词误命中：「打算」里的「算」不是赋值，「指定 / 指标」里的「指」也不是。
_ASSIGN_RE = re.compile(
    r"(?P<entity>[^，。；,;、？！?!]{1,20}?)\s*[，,]?\s*"
    r"(?:指代|指的是|是指|指(?!定|令|标|数|责|望|导|出|示|挥|派|南|针|向|点|明|正|使|引)|"
    r"代表|算作|(?<!打)算|改成|理解为|当作)\s*"
    r"(?P<value>[^，。；,;、？！?!]{1,40})"
)

_SYSTEM_PROMPT = """你是长期记忆纠正抽取器。判断用户这句话是否在明确纠正一个长期说法（别名、称呼、比赛事实），并抽取字段。

只输出 JSON：
{"is_correction": true, "entity": "", "attribute": "", "value": "", "kind": "preference", "intent": "permanent", "scope": {}}

规则：
- 只是提问、分析请求或闲聊 → {"is_correction": false}（没有问号也算，例如「这次红牛指的是哪支车队」）
- 用户在拒绝保存（不要记、别记、不要长期保存、不要永久记住、以后不要这样、取消、忘掉、作废等）→ {"is_correction": false}
- attribute：别名叫法填「指代」；比赛事实填规范键（round、points、team_name、driver_name、length_km 等）
- kind：个人叫法/习惯 → preference；客观赛事数据 → fact
- intent：以后/一直/记住 → permanent；这次/暂时/今天 → temporary；看不出 → unknown
- scope 只填 season 与 round，没有就留空对象"""


@dataclass
class Correction:
    entity: str
    attribute: str
    value: str
    kind: str = "preference"
    intent: str = UNKNOWN
    scope: dict = field(default_factory=dict)
    source: str = "rule"   # rule / model


# ---- 跨轮确认（M1-4l）----
# 意图不明时先反问「以后都这样，还是只是这一次」，把待确认内容按（用户，会话）暂存，
# 等用户下一句回答。进程内保存、有有效期；处理后清除，其他会话不能确认。

CANCEL = "cancel"
AMBIGUOUS = "ambiguous"

PENDING_TTL_SECONDS = 600
_PENDING_MAX = 200
_pending: dict[tuple[str, str], tuple[Correction, str, float]] = {}


def _expire_pending() -> None:
    now = time.monotonic()
    for key in [k for k, entry in _pending.items() if now - entry[2] > PENDING_TTL_SECONDS]:
        _pending.pop(key, None)


def remember_pending(owner_id, session_id, correction: Correction, prompt: str) -> bool:
    """暂存一条待确认的纠正。没有归属或会话就不暂存（没法按会话隔离）。"""
    if not (owner_id or "").strip() or not (session_id or "").strip():
        return False
    _expire_pending()
    if len(_pending) >= _PENDING_MAX:
        oldest = min(_pending, key=lambda key: _pending[key][2])
        _pending.pop(oldest, None)
    _pending[(str(owner_id), str(session_id))] = (correction, prompt or "", time.monotonic())
    return True


def peek_pending(owner_id, session_id) -> tuple[Correction, str] | None:
    """某位用户某个会话的待确认内容（纠正 + 用户当时的原话）；没有或已过期返回 None。"""
    key = (str(owner_id or ""), str(session_id or ""))
    entry = _pending.get(key)
    if entry is None:
        return None
    correction, prompt, stamp = entry
    if time.monotonic() - stamp > PENDING_TTL_SECONDS:
        _pending.pop(key, None)
        return None
    return correction, prompt


def clear_pending(owner_id, session_id) -> None:
    _pending.pop((str(owner_id or ""), str(session_id or "")), None)


# 只认短句回答；带赋值结构、分析请求或疑问词的句子按新消息处理
MAX_REPLY_LEN = 24
_REPLY_PERMANENT_MARKERS = (
    "以后", "一直", "永久", "永远", "长期", "从此", "默认",
    "记住", "保存", "记下来", "记下", "存起来", "存下",
)
_REPLY_TEMPORARY_MARKERS = ("这次", "本次", "暂时", "临时", "仅此")
# 拒绝优先于肯定关键词（M1-4n）：「不要长期保存」「以后不要这样」是取消，不是确认
_REPLY_NEGATIONS = (
    "不要", "别", "不用", "不需要", "不想", "不打算", "甭", "不是", "不对", "不行", "没有", "算了",
)
# 回答要确实指向待确认的那条：提到它、明确说记住，或整句只有标记词与语气词
_REPLY_ANAPHORA = ("这样", "这么", "那样", "那么", "这条", "它")
_REPLY_MEMORY_VERBS = ("记住", "保存", "记下来", "记下", "存起来", "存下")
_REPLY_FILLERS = (
    "是的", "好的", "好", "嗯", "对的", "对", "是", "就", "都", "只", "仅", "先", "也", "还",
    "的", "了", "吧", "呢", "啊", "呀", "哦", "嘛",
)
_REPLY_LATER = ("再说", "再看", "再聊", "再讲", "再问", "再提")


def _refers_to_pending(text: str) -> bool:
    """这句回答是不是在说待确认的那条。

    「以后都这样」「仅这次」算；「以后比赛会更精彩」只是顺口带了「以后」，不算。
    """
    if any(word in text for word in _REPLY_ANAPHORA + _REPLY_MEMORY_VERBS):
        return True
    rest = text
    words = _REPLY_PERMANENT_MARKERS + _REPLY_TEMPORARY_MARKERS + _REPLY_FILLERS
    for word in sorted(words, key=len, reverse=True):
        rest = rest.replace(word, "")
    return rest.strip() == ""


def classify_reply(prompt: str) -> str | None:
    """有待确认的纠正时，判断这句话是不是对「以后都这样，还是只是这一次」的回答。

    返回 permanent / temporary / cancel / ambiguous；不是回答则返回 None。
    """
    text = (prompt or "").strip()
    if not text or len(text) > MAX_REPLY_LEN or any(word in text for word in _REPLY_LATER):
        return None
    if (_ASSIGN_RE.search(text) or any(m in text for m in _ANALYSIS_MARKERS)
            or any(m in text for m in _QUESTION_MARKERS)):
        return None
    if is_refusal(text) or any(word in text for word in _REPLY_NEGATIONS):
        return CANCEL
    permanent = any(m in text for m in _REPLY_PERMANENT_MARKERS)
    temporary = any(m in text for m in _REPLY_TEMPORARY_MARKERS)
    if not permanent and not temporary:
        return None
    if not _refers_to_pending(text):
        return None  # 换了个话题：不是回答
    if permanent and temporary:
        return AMBIGUOUS
    return PERMANENT if permanent else TEMPORARY


def is_refusal(text: str) -> bool:
    """这句话是否在明确拒绝保存（M1-4h）。"""
    return bool(_REFUSAL_RE.search(text or ""))


def _strip_prefixes(text: str) -> str:
    """去掉实体前面的范围词、虚词与「我说 / 以后」这类前缀，只留实体本身。"""
    out = (text or "").strip()
    for _ in range(8):
        before = out
        out = _LEADING_SCOPE_RE.sub("", out).strip()
        for prefix in _ENTITY_PREFIXES:
            if out.startswith(prefix) and len(out) > len(prefix):
                out = out[len(prefix):].strip()
                break
        for filler in _LEADING_FILLERS:
            if out.startswith(filler) and len(out) > len(filler):
                out = out[len(filler):].strip()
                break
        if out.startswith("的") and len(out) > 1:
            out = out[1:].strip()
        if out == before:
            break
    return out


def _intent_of(prompt: str) -> str:
    permanent = any(m in prompt for m in _PERMANENT_MARKERS)
    temporary = any(m in prompt for m in _TEMP_MARKERS)
    if permanent and not temporary:
        return PERMANENT
    if temporary and not permanent:
        return TEMPORARY
    return UNKNOWN


def _scope_of(prompt: str) -> dict:
    scope: dict = {}
    year = re.search(r"(20\d{2})", prompt)
    if year:
        scope["season"] = int(year.group(1))
    round_match = re.search(r"第\s*(\d+)\s*站|\b[rR](\d+)\b", prompt)
    if round_match:
        scope["round"] = int(round_match.group(1) or round_match.group(2))
    return scope


def looks_like_correction(prompt: str) -> bool:
    """便宜的预筛：像纠正才值得花一次模型调用。"""
    text = (prompt or "").strip()
    if not text or is_refusal(text):
        return False
    if any(m in text for m in _ANALYSIS_MARKERS) or any(m in text for m in _QUESTION_MARKERS):
        return False
    return bool(_ASSIGN_RE.search(text)) or any(m in text for m in ("指", "是", "记住", "以后"))


def detect_by_rule(prompt: str) -> Correction | None:
    """规则识别：只认别名叫法这类纠正。"""
    text = (prompt or "").strip()
    if not text or is_refusal(text) or any(m in text for m in _ANALYSIS_MARKERS):
        return None
    if any(m in text for m in _QUESTION_MARKERS):
        return None
    match = _ASSIGN_RE.search(text)
    if not match:
        return None
    entity = _strip_prefixes(match.group("entity"))
    value = match.group("value").strip()
    if not entity or not value:
        return None
    return Correction(
        entity=entity,
        attribute="指代",
        value=value,
        kind="preference",
        intent=_intent_of(text),
        scope=_scope_of(text),
        source="rule",
    )


def _parse_model(text: str) -> Correction | None:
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
        return None
    if not isinstance(data, dict) or not data.get("is_correction"):
        return None
    entity = str(data.get("entity") or "").strip()
    value = str(data.get("value") or "").strip()
    if not entity or not value:
        return None
    kind = "fact" if data.get("kind") == "fact" else "preference"
    intent = data.get("intent") if data.get("intent") in (PERMANENT, TEMPORARY, UNKNOWN) else UNKNOWN
    scope = data.get("scope") if isinstance(data.get("scope"), dict) else {}
    scope = {k: v for k, v in scope.items() if k in ("season", "round")}
    return Correction(
        entity=entity,
        attribute=str(data.get("attribute") or ("指代" if kind == "preference" else "")).strip(),
        value=value,
        kind=kind,
        intent=intent,
        scope=scope,
        source="model",
    )


async def detect_by_model(prompt: str) -> Correction | None:
    """模型兜底：规则判不出来时抽取结构化字段。"""
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    kwargs: dict = {"model": LLM_MODEL, "max_tokens": 300, "messages": messages}
    if "reasoner" not in LLM_MODEL:
        kwargs["temperature"] = 0
    try:
        client = get_client()
        response = await retry_async(
            lambda: asyncio.to_thread(client.chat.completions.create, **kwargs),
            name="memory_intake",
            attempts=2,
            base_delay=0.5,
            max_delay=2.0,
            timeout=30.0,
        )
        text = response.choices[0].message.content or ""
    except Exception as e:  # noqa: BLE001
        logger.warning(f"纠正抽取失败，按普通对话处理: {e}")
        return None

    usage = getattr(response, "usage", None)
    if usage is not None:
        token_tracker.record(
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        )
    return _parse_model(text)


async def detect(prompt: str) -> Correction | None:
    """识别一句话是否是明确纠正；不是则返回 None。"""
    if is_refusal(prompt):
        return None  # 明确拒绝保存：规则和模型都不碰（M1-4h）
    rule = detect_by_rule(prompt)
    if rule is not None:
        return rule
    if not looks_like_correction(prompt):
        return None
    return await detect_by_model(prompt)


# ---- 本轮明确指定的临时指代（M1-5b）----
# 用户在这一轮明确说「这次 X 指 Y」时，回答必须按 Y 理解。检索侧已经排除了冲突的长期偏好
# （override_filter），但真实模型仍会按通常叫法作答并反过来纠正用户，还需要一句明确指令。
# 这里只用规则、只读当前这句话：不调模型、不读写长期记忆，与长期记忆开关无关。
# 只认「X 指 / 代表 / 理解为 Y」这类指代说法，且实体和值都必须是名字样的短词：
# 随口一句「这次把轮次改成 8」不能变成指令，比赛事实仍由工具核验。

_TURN_SENTENCE_SPLIT = re.compile(r"[。；;？！?!\n]+")
_TURN_PART_SPLIT = re.compile(r"[，,]+")
_TURN_ASSIGN_RE = re.compile(
    r"(?P<entity>[^，。；,;、？！?!]{1,20}?)\s*[，,]?\s*"
    r"(?:指代|指的是|是指|指(?!定|令|标|数|责|望|导|出|示|挥|派|南|针|向|点|明|正|使|引)|"
    r"代表|理解为|当作)\s*"
    r"(?P<value>[^，。；,;、？！?!]{1,40})"
)
_TURN_ASSIGN_VERBS = ("指代", "指的是", "是指", "指", "代表", "理解为", "当作")
# 出现这些词的实体或值更像可核验的比赛事实（轮次、积分、圈速……），不当成指代
_TURN_FACT_WORDS = (
    "轮次", "积分", "圈速", "名次", "位置", "成绩", "时间", "长度", "距离", "赛季", "年份",
    "第", "站", "圈", "分", "秒",
)
# 值里出现这些词说明不是一次明确的指定：选择问、修饰语、语气词
_TURN_VALUE_REJECT = ("的", "还是", "或者", "呢", "吧", "啊")
_TURN_VALUE_BAD_PREFIX = ("是", "叫", "为", "不", "没", "并非")

_TURN_DIRECTIVE_HEADER = "## 本轮用户明确指定的指代（仅本次有效）"


def _has_turn_markers(text: str) -> bool:
    """这句话里有没有提问词或分析请求词。"""
    return (any(m in text for m in _QUESTION_MARKERS)
            or any(m in text for m in _ANALYSIS_MARKERS))


def _is_name_like(text: str, limit: int) -> bool:
    """看起来像名字：长度有限、没有数字、没有事实类词。"""
    if not text or len(text) > limit or re.search(r"[0-9０-９]", text):
        return False
    return not any(word in text for word in _TURN_FACT_WORDS)


def _usable_turn_pair(entity: str, value: str) -> bool:
    if not _is_name_like(entity, 12) or "的" in entity:
        return False
    if not _is_name_like(value, 40):
        return False
    if value.startswith(_TURN_VALUE_BAD_PREFIX) or any(w in value for w in _TURN_VALUE_REJECT):
        return False
    # 一句话里塞了两个指代时，值会连带吞下后面的部分：宁可不给指令
    return not any(verb in value for verb in _TURN_ASSIGN_VERBS)


def _turn_candidates(sentence: str) -> list[str]:
    """整句没有提问或分析词就整句看；混在一起（「这次红牛指 X，红牛是谁？」）按逗号切开。"""
    text = (sentence or "").strip()
    if not text:
        return []
    if not _has_turn_markers(text):
        return [text]
    return [part.strip() for part in _TURN_PART_SPLIT.split(text) if part.strip()]


def temporary_assignments(prompt: str) -> list[dict]:
    """本轮明确给出的临时指代：按出现顺序返回 [{entity, value}]，重复的只留一次。"""
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for sentence in _TURN_SENTENCE_SPLIT.split(prompt or ""):
        for part in _turn_candidates(sentence):
            if _has_turn_markers(part) or is_refusal(part) or _intent_of(part) != TEMPORARY:
                continue
            for match in _TURN_ASSIGN_RE.finditer(part):
                entity = _strip_prefixes(match.group("entity"))
                value = match.group("value").strip()
                if not _usable_turn_pair(entity, value):
                    continue
                key = (entity.casefold(), value.casefold())
                if key in seen:
                    continue
                seen.add(key)
                found.append({"entity": entity, "value": value})
    return found


def render_turn_directive(prompt: str) -> str:
    """给 Agent 的本轮指代指令；这句话没有明确指定时返回空串。"""
    items = temporary_assignments(prompt)
    if not items:
        return ""
    lines = "\n".join(f"- 「{item['entity']}」指 {item['value']}" for item in items)
    return (
        f"{_TURN_DIRECTIVE_HEADER}\n"
        "用户在当前这句话里明确指定了下面的指代，回答时必须照此理解，不要按通常叫法纠正用户。\n"
        f"{lines}"
    )
