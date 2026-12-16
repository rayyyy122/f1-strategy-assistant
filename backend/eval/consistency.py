"""自洽分评估器 —— 判定 Agent 的最终答案与其证据是否内部一致。

设计约束：
1. 纯确定性：不调用 LLM、不依赖赛后真实结果，因此不存在数据泄漏问题。
2. 证据缺失一律记 na，不猜测；na 不计入分母，并单独报告「可验证覆盖率」。
3. 「引用数字溯源」不计入分数，但结论分三态：有依据 / 与证据冲突 / 证据缺失。
   证据只取工具返回的结果与编排器预加载的 state.race_data；其他 Agent 的输出是
   待核验的主张，不算证据。轨迹没有工具证据时标为「无法核验」，不猜。

退化率语义沿用项目自身约定（backend/tools/tire_tools.py）：
退化率 d 的单位是 s/lap，累计损失约等于 d × 圈数，单圈损失超过 1.5s 视为不可用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterator

PASS = "pass"
WARN = "warn"
FAIL = "fail"
NA = "na"
# 轨迹没有工具证据（旧轨迹）时，数字溯源无法核验：既不判对也不判错
UNVERIFIABLE = "unverifiable"

_STATUS_VALUE = {PASS: 1.0, WARN: 0.5, FAIL: 0.0, UNVERIFIABLE: 0.0}

DRY_COMPOUNDS = {"SOFT", "MEDIUM", "HARD"}
WET_COMPOUNDS = {"INTERMEDIATE", "WET"}

# 项目自身约定（tire_tools._estimate_stint_length 的 max_loss_per_lap）：
# 轮胎可用圈数上限 ≈ 1.5 / 退化率。
MAX_LOSS_PER_LAP = 1.5
# stint 长度相对「自身退化率推算上限」的倍数阈值。
# 用比值而不是绝对损失预算，是因为真实答案普遍落在 1.5-2.0s 区间，
# 绝对预算会把合理策略也判成告警。
STINT_RATIO_WARN = 1.15
STINT_RATIO_FAIL = 1.5

_RAIN_RE = re.compile(r"降雨|下雨|雨天|雨胎|半雨|全雨|\brain\b|\bwet\b|湿滑|湿地", re.IGNORECASE)


# ---------------------------------------------------------------- 数据结构


@dataclass
class RuleResult:
    rule_id: str
    name: str
    status: str
    weight: float
    detail: str = ""
    evidence: dict = field(default_factory=dict)
    scored: bool = True

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "status": self.status,
            "weight": self.weight,
            "scored": self.scored,
            "detail": self.detail,
            "evidence": self.evidence,
        }


@dataclass
class TraceReport:
    trace_id: str
    score: float
    coverage: float
    results: list[RuleResult]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "score": self.score,
            "coverage": self.coverage,
            "notes": self.notes,
            "results": [r.to_dict() for r in self.results],
        }


# ---------------------------------------------------------------- 解析工具


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _parse_lap_time(value: str) -> float | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2}(?:\.\d+)?)\s*", value or "")
    if not m:
        return None
    return int(m.group(1)) * 60 + float(m.group(2))


_LAP_RANGE_RE = re.compile(r"第?\s*(\d{1,3})\s*[-–—~至到]\s*(\d{1,3})\s*圈")
_LAP_SINGLE_RE = re.compile(r"第\s*(\d{1,3})\s*圈")
_BARE_RANGE_RE = re.compile(r"(\d{1,3})\s*[-–—~至到]\s*(\d{1,3})")


def _parse_window_text(text: str, require_lap_context: bool = True) -> list[tuple[int, int]]:
    """从文本中提取进站窗口。

    require_lap_context=True 时只接受带「圈」上下文的区间，
    避免把「赛道温度<18-20°C」这类无关区间误当成进站窗口。
    """
    text = text or ""
    windows: list[tuple[int, int]] = []
    pattern = _LAP_RANGE_RE if require_lap_context else _BARE_RANGE_RE
    for m in pattern.finditer(text):
        windows.append((int(m.group(1)), int(m.group(2))))
    if windows:
        return windows
    for m in _LAP_SINGLE_RE.finditer(text):
        n = int(m.group(1))
        windows.append((n, n))
    return windows


def _parse_windows(value: Any, require_lap_context: bool = True) -> list[tuple[int, int]]:
    """把 pit_window（字符串 / dict / list）解析成 (start, end) 列表。"""
    if value is None:
        return []
    if isinstance(value, dict):
        out: list[tuple[int, int]] = []
        for v in value.values():
            out.extend(_parse_windows(v, require_lap_context=False))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            out.extend(_parse_windows(v, require_lap_context=False))
        return out
    if isinstance(value, str):
        return _parse_window_text(value, require_lap_context)
    return []


def _count_windows(value: Any) -> int:
    """统计 pit_window 里的停站窗口个数；字符串中的条件备选不重复计数。"""
    if value is None:
        return 0
    if isinstance(value, dict):
        return sum(1 for v in value.values() if _parse_windows(v, require_lap_context=False))
    if isinstance(value, (list, tuple)):
        return sum(1 for v in value if _parse_windows(v, require_lap_context=False))
    if isinstance(value, str):
        return 1 if _parse_window_text(value) else 0
    return 0


def _parse_stops(text: str) -> int | None:
    if not text:
        return None
    for token, n in (("一停", 1), ("二停", 2), ("三停", 3), ("四停", 4)):
        if token in text:
            return n
    m = re.search(r"(\d)\s*[- ]?\s*stops?", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d)\s*次进站", text)
    if m:
        return int(m.group(1))
    m = re.search(r"进站\s*(\d)\s*次", text)
    if m:
        return int(m.group(1))
    return None


_COMPOUND_PATTERNS: list[tuple[str, str]] = [
    (r"\bSOFT\b", "SOFT"),
    (r"软胎", "SOFT"),
    (r"\bMEDIUM\b", "MEDIUM"),
    (r"中性胎", "MEDIUM"),
    (r"中胎", "MEDIUM"),
    (r"\bHARD\b", "HARD"),
    (r"硬胎", "HARD"),
    (r"\bINTERMEDIATE\b", "INTERMEDIATE"),
    (r"半雨胎", "INTERMEDIATE"),
    (r"半雨", "INTERMEDIATE"),
    (r"\bWET\b", "WET"),
    (r"全雨胎", "WET"),
    (r"全雨", "WET"),
    (r"雨胎", "WET"),
]


def _extract_compounds(text: str) -> set[str]:
    """抽取文本中提到的轮胎配方。已匹配片段会被抹掉，避免「半雨胎」被重复归类。"""
    found: set[str] = set()
    remaining = text or ""

    for pattern, name in _COMPOUND_PATTERNS:
        def _repl(_m: re.Match, _name: str = name) -> str:
            found.add(_name)
            return " "

        remaining = re.sub(pattern, _repl, remaining, flags=re.IGNORECASE)
    return found


def _normalize_compound(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    found = _extract_compounds(value)
    if len(found) == 1:
        return next(iter(found))
    return value.strip().upper()


def _parse_position(text: str) -> int | None:
    m = re.search(r"P\s*(\d{1,2})", text or "", re.IGNORECASE)
    return int(m.group(1)) if m else None


def _iter_numbers(obj: Any) -> Iterator[float]:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        yield float(obj)
        return
    if isinstance(obj, str):
        lap = _parse_lap_time(obj)
        if lap is not None:
            yield lap
            return
        try:
            yield float(obj.strip())
        except ValueError:
            return
        return
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_numbers(v)
        return
    if isinstance(obj, (list, tuple, set)):
        for v in obj:
            yield from _iter_numbers(v)


_CLAIM_RE = re.compile(
    r"(?P<laptime>\d{1,2}:\d{2}\.\d{3})"
    r"|(?P<pct>\d+(?:\.\d+)?)\s*%"
    r"|(?P<dec>\d+\.\d+)"
)


def _extract_claims(text: str) -> list[dict]:
    """抽取答案里「像数据引用」的数字：小数、百分比、圈速。整数（圈数、名次）不查。"""
    claims: list[dict] = []
    for m in _CLAIM_RE.finditer(text or ""):
        if m.group("laptime"):
            value = _parse_lap_time(m.group("laptime"))
            kind = "laptime"
        elif m.group("pct"):
            value = float(m.group("pct"))
            kind = "pct"
        else:
            value = float(m.group("dec"))
            kind = "dec"
        if value is not None:
            claims.append({
                "raw": m.group(0).strip(),
                "kind": kind,
                "value": value,
                "span": (m.start(), m.end()),
            })
    return claims


def _claim_matches(claim: dict, evidence: list[float]) -> bool:
    v = claim["value"]
    for e in evidence:
        if claim["kind"] == "pct":
            if abs(e - v) <= 0.05 or abs(e - v / 100.0) <= 0.005:
                return True
        else:
            tol = max(0.05, 0.005 * abs(e))
            if abs(e - v) <= tol:
                return True
    return False


# ---------------------------------------------------------------- 证据索引与三态判定

# 证据叶子字段 → 规范化字段名（只登记实际会出现在工具结果里的键）
_FIELD_ALIASES: dict[str, str] = {
    "air_temp": "air_temp", "air_temp_c": "air_temp",
    "track_temp": "track_temp", "track_temp_c": "track_temp",
    "humidity": "humidity", "humidity_pct": "humidity",
    "wind_speed": "wind_speed", "wind_speed_kmh": "wind_speed",
    "degradation_rate": "degradation",
    "base_degradation": "degradation",
    "adjusted_degradation": "degradation",
    "avg_time": "lap_time",
    "Q1": "lap_time", "Q2": "lap_time", "Q3": "lap_time",
    "q3_time": "lap_time", "lap_record": "lap_time",
    "gap_to_pole": "gap_to_pole",
    "points": "points",
    "estimated_useful_laps": "stint_laps", "laps": "stint_laps",
}

# 答案里数字附近的关键词 → 规范化字段名（用于判断这个数字说的是什么）。
# 只收「主语词」，不收纯单位词（s/lap、秒/圈）：单位词会吸附到附近任何数字上，
# 把「历史一停 80%」错归到退化率。只有主语词才能说明这个数字说的是哪个字段。
_KEYWORD_FIELDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"退化率|磨损率"), "degradation"),
    (re.compile(r"赛道温度|路面温度|地表温度"), "track_temp"),
    (re.compile(r"气温"), "air_temp"),
    (re.compile(r"湿度"), "humidity"),
    (re.compile(r"风速"), "wind_speed"),
    (re.compile(r"圈速|单圈|杆位圈|排位圈"), "lap_time"),
    (re.compile(r"差距|落后杆位|与杆位"), "gap_to_pole"),
    (re.compile(r"积分"), "points"),
]

# 字段的量纲：百分比字段只和百分比数字比，时间/数值字段不接百分比。
# 量纲对不上时按「无法对齐字段」处理，避免把 80% 拿去和退化率比。
_PCT_FIELDS = {"humidity"}

_CLAIM_WINDOW = 30

SUPPORTED = "supported"
CONFLICT = "conflict"
MISSING = "missing"


def _walk_evidence(obj: Any, path: str, ref: dict, index: dict[str, list[dict]]) -> None:
    """遍历证据结果，把可比较的数字按规范化字段登记进索引。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            _walk_evidence(v, f"{path}.{k}" if path else str(k), ref, index)
        return
    if isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _walk_evidence(v, f"{path}[{i}]", ref, index)
        return

    leaf = path.rsplit(".", 1)[-1]
    field = _FIELD_ALIASES.get(leaf)
    if field is None:
        return
    number = next(_iter_numbers(obj), None)
    if number is None:
        return
    index.setdefault(field, []).append({"value": number, "path": path, **ref})


def _build_field_index(race_data: dict, tool_evidence: list[dict]) -> dict[str, list[dict]]:
    """字段 → 该字段在证据里的所有取值及其出处。"""
    index: dict[str, list[dict]] = {}
    if race_data:
        _walk_evidence(
            race_data,
            "",
            {"tool": "_preload", "source": "state.race_data（编排器预加载）", "called_at": None},
            index,
        )
    for i, record in enumerate(tool_evidence):
        ref = {
            "tool": record.get("tool"),
            "source": record.get("source"),
            "called_at": record.get("called_at"),
            "evidence_index": i,
        }
        _walk_evidence(record.get("result"), "", ref, index)
    return index


def _field_for_claim(text: str, start: int, end: int) -> str | None:
    """数字附近最近的字段关键词。

    取最近而不是列表里第一个：一句里常同时出现多个字段
    （「赛道温度 31.2°C，中性胎退化率 0.092」），先到先得会把 31.2 归给退化率。
    """
    lo = max(0, start - _CLAIM_WINDOW)
    hi = min(len(text), end + _CLAIM_WINDOW)
    window = text[lo:hi]
    rel_start, rel_end = start - lo, end - lo

    best: tuple[int, str] | None = None
    for pattern, field in _KEYWORD_FIELDS:
        for m in pattern.finditer(window):
            if m.end() <= rel_start:
                dist = rel_start - m.end()
            elif m.start() >= rel_end:
                dist = m.start() - rel_end
            else:
                dist = 0
            if best is None or dist < best[0]:
                best = (dist, field)
    return best[1] if best else None


def _classify_claim(
    claim: dict,
    text: str,
    field_index: dict[str, list[dict]],
    evidence_numbers: list[float],
) -> dict:
    """把一个数字判成 有依据 / 与证据冲突 / 证据缺失，并带上可定位的证据引用。"""
    start, end = claim["span"]
    field = _field_for_claim(text, start, end)
    if field and (claim["kind"] == "pct") != (field in _PCT_FIELDS):
        field = None  # 量纲对不上，不做字段级判定

    out: dict = {"raw": claim["raw"], "kind": claim["kind"], "value": claim["value"]}

    if field:
        entries = field_index.get(field) or []
        out["field"] = field
        if not entries:
            out["status"] = MISSING
            out["reason"] = f"证据里没有 {field} 字段"
            return out
        matched = [e for e in entries if _claim_matches(claim, [e["value"]])]
        out["status"] = SUPPORTED if matched else CONFLICT
        out["evidence_refs"] = (matched or entries)[:3]
        out["evidence_values"] = sorted({round(e["value"], 3) for e in entries})[:10]
        return out

    if _claim_matches(claim, evidence_numbers):
        out["status"] = SUPPORTED
    else:
        out["status"] = MISSING
        out["reason"] = "数字附近没有可对齐的字段关键词，且未在证据数字中命中"
    return out


def _join_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(_join_text(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_join_text(v) for v in value.values())
    return str(value)


# ---------------------------------------------------------------- 上下文


@dataclass
class _Ctx:
    race_data: dict
    weather: dict
    qualifying: list
    longruns: dict
    tire: dict
    synth: dict
    synth_text: str
    strategy_text: str
    tire_window: tuple[int, int] | None
    synth_windows: list[tuple[int, int]]
    primary_window: tuple[int, int] | None
    window_count: int
    stops: int | None
    position: int | None
    synth_compounds: set[str]
    tire_compound: str | None
    rain: bool | None
    rain_sessions: list[str]
    evidence_numbers: list[float]
    tool_evidence: list[dict]
    field_index: dict[str, list[dict]]
    completeness: int


def _build_context(trace: dict) -> _Ctx:
    state = trace.get("state") or {}
    race_data = state.get("race_data") or {}
    outputs = trace.get("agent_outputs") or {}
    synth = outputs.get("synthesis") or trace.get("final_prediction") or {}
    tire = outputs.get("tire_strategist") or {}
    upstream = {
        "race_context": outputs.get("race_context") or {},
        "tire_strategist": tire,
        "competitor_analyst": outputs.get("competitor_analyst") or {},
    }

    weather = race_data.get("weather") or {}
    qualifying = race_data.get("qualifying") or []
    longruns = race_data.get("practice_longruns") or {}

    rain_sessions = [
        s for s, w in weather.items()
        if isinstance(w, dict) and bool(w.get("rainfall"))
    ]
    rain = bool(rain_sessions) if weather else None

    start = _as_float(tire.get("pit_window_start"))
    end = _as_float(tire.get("pit_window_end"))
    tire_window = (int(start), int(end)) if start is not None and end is not None else None

    strategy_text = _join_text(synth.get("recommended_strategy"))
    pit_text = _join_text(synth.get("pit_window"))
    synth_text = " ".join([
        strategy_text,
        pit_text,
        _join_text(synth.get("reasoning")),
        _join_text(synth.get("key_assumptions")),
        _join_text(synth.get("risk_factors")),
        _join_text(synth.get("alternatives")),
        _join_text(synth.get("predicted_position")),
    ])

    # 证据只来自数据：工具返回的结果 + 编排器预加载的 race_data。
    # 上游 Agent 输出是待核验的主张，不作为证据。
    tool_evidence = trace.get("evidence") or []
    evidence_numbers: list[float] = list(_iter_numbers(race_data))
    for record in tool_evidence:
        evidence_numbers.extend(_iter_numbers(record.get("result")))
    field_index = _build_field_index(race_data, tool_evidence)

    completeness = sum(1 for block in (weather, qualifying, longruns) if block)

    synth_windows = _parse_windows(synth.get("pit_window"))

    return _Ctx(
        race_data=race_data,
        weather=weather,
        qualifying=qualifying,
        longruns=longruns,
        tire=tire,
        synth=synth,
        synth_text=synth_text,
        strategy_text=strategy_text,
        tire_window=tire_window,
        synth_windows=synth_windows,
        primary_window=synth_windows[0] if synth_windows else None,
        window_count=_count_windows(synth.get("pit_window")),
        stops=_parse_stops(strategy_text or synth_text),
        position=_parse_position(_join_text(synth.get("predicted_position"))),
        synth_compounds=_extract_compounds(strategy_text + " " + pit_text),
        tire_compound=_normalize_compound(tire.get("recommended_compound")),
        rain=rain,
        rain_sessions=rain_sessions,
        evidence_numbers=evidence_numbers,
        tool_evidence=tool_evidence,
        field_index=field_index,
        completeness=completeness,
    )


# ---------------------------------------------------------------- 规则


def rule_structure(ctx: _Ctx) -> RuleResult:
    """R1 结构完整性：必需字段是否齐全。"""
    required_synth = ("recommended_strategy", "pit_window", "predicted_position", "confidence")
    required_tire = ("recommended_compound", "pit_window_start", "pit_window_end", "confidence")
    optional = (
        ("synthesis", ctx.synth, "key_assumptions"),
        ("synthesis", ctx.synth, "risk_factors"),
        ("synthesis", ctx.synth, "alternatives"),
        ("tire_strategist", ctx.tire, "stint_length_estimate"),
    )

    missing = [f"synthesis.{k}" for k in required_synth if _is_missing(ctx.synth.get(k))]
    missing += [f"tire_strategist.{k}" for k in required_tire if _is_missing(ctx.tire.get(k))]

    optional_missing = [
        f"{owner}.{k}" for owner, src, k in optional if _is_missing(src.get(k))
    ]

    if missing:
        return RuleResult("R1", "结构完整性", FAIL, 1.0,
                          "缺少必需字段: " + ", ".join(missing),
                          {"missing": missing})
    if optional_missing:
        return RuleResult("R1", "结构完整性", WARN, 1.0,
                          "缺少可选字段: " + ", ".join(optional_missing),
                          {"missing_optional": optional_missing})
    return RuleResult("R1", "结构完整性", PASS, 1.0, "必需与可选字段齐全")


def rule_window_sanity(ctx: _Ctx) -> RuleResult:
    """R2 数值合法性：进站窗口与预测名次是否在合理范围。"""
    problems: list[str] = []
    checked = False

    if ctx.tire_window:
        checked = True
        s, e = ctx.tire_window
        if s < 1:
            problems.append(f"轮胎 Agent 进站窗口开始圈数无效: {s}")
        if e > 80:
            problems.append(f"轮胎 Agent 进站窗口结束圈数超出范围: {e}")
        if s >= e:
            problems.append(f"轮胎 Agent 进站窗口开始 >= 结束 ({s} >= {e})")

    for s, e in ctx.synth_windows:
        checked = True
        if s < 1 or e > 80 or s > e:
            problems.append(f"综合答案进站窗口非法: {s}-{e}")

    if ctx.position is not None:
        checked = True
        if not 1 <= ctx.position <= 20:
            problems.append(f"预测名次超出 1-20: P{ctx.position}")

    if not checked:
        return RuleResult("R2", "数值合法性", NA, 1.0, "没有可校验的窗口或名次")
    if problems:
        return RuleResult("R2", "数值合法性", FAIL, 1.0, "; ".join(problems),
                          {"problems": problems})
    return RuleResult("R2", "数值合法性", PASS, 1.0, "窗口与名次均在合理范围")


def rule_cross_agent_window(ctx: _Ctx) -> RuleResult:
    """R3 跨 Agent 进站窗口一致：综合答案的窗口应落在轮胎 Agent 给的窗口内。"""
    if not ctx.tire_window or ctx.primary_window is None:
        return RuleResult("R3", "跨 Agent 窗口一致", NA, 2.0,
                          "缺少轮胎 Agent 窗口或综合答案窗口")

    ts, te = ctx.tire_window
    ss, se = ctx.primary_window
    overlap = min(te, se) - max(ts, ss)
    gap = max(0, max(ts, ss) - min(te, se))

    evidence = {"tire_window": [ts, te], "synth_first_window": [ss, se],
                "overlap": overlap, "gap": gap}

    if overlap > 0:
        status = PASS
        detail = f"综合窗口 {ss}-{se} 与轮胎 Agent 窗口 {ts}-{te} 重叠 {overlap} 圈"
    elif gap <= 3:
        status = WARN
        detail = f"综合窗口 {ss}-{se} 与轮胎 Agent 窗口 {ts}-{te} 不重叠，但仅差 {gap} 圈"
    else:
        status = FAIL
        detail = f"综合窗口 {ss}-{se} 与轮胎 Agent 窗口 {ts}-{te} 完全脱节（相差 {gap} 圈）"

    # 结构化多停窗口（pit_window 为 dict / list）还应按时间递增且互不重叠
    if ctx.window_count > 1:
        ordered = sorted(ctx.synth_windows)
        for (a1, b1), (a2, b2) in zip(ordered, ordered[1:]):
            if a2 <= b1:
                status = WARN if status == PASS else status
                detail += f"；多停窗口 {a1}-{b1} 与 {a2}-{b2} 重叠或顺序异常"
                break

    return RuleResult("R3", "跨 Agent 窗口一致", status, 2.0, detail, evidence)


def rule_compound_consistency(ctx: _Ctx) -> RuleResult:
    """R4 配方跨 Agent 一致：综合答案推荐的配方应包含轮胎 Agent 的推荐配方。"""
    if not ctx.tire_compound:
        return RuleResult("R4", "跨 Agent 配方一致", NA, 1.5,
                          "轮胎 Agent 未给出 recommended_compound")
    if not ctx.synth_compounds:
        return RuleResult("R4", "跨 Agent 配方一致", WARN, 1.5,
                          "综合答案未明确提到轮胎配方，无法核对",
                          {"tire_compound": ctx.tire_compound})

    if ctx.tire_compound in ctx.synth_compounds:
        return RuleResult("R4", "跨 Agent 配方一致", PASS, 1.5,
                          f"综合答案包含轮胎 Agent 推荐的 {ctx.tire_compound}",
                          {"tire_compound": ctx.tire_compound,
                           "synth_compounds": sorted(ctx.synth_compounds)})

    only_wet = ctx.synth_compounds <= WET_COMPOUNDS
    if only_wet and ctx.tire_compound in DRY_COMPOUNDS:
        if ctx.rain:
            return RuleResult("R4", "跨 Agent 配方一致", PASS, 1.5,
                              "综合答案改推雨胎，与降雨证据一致（轮胎 Agent 未建模降雨）",
                              {"tire_compound": ctx.tire_compound,
                               "synth_compounds": sorted(ctx.synth_compounds)})
        return RuleResult("R4", "跨 Agent 配方一致", WARN, 1.5,
                          f"综合答案只提雨胎 {sorted(ctx.synth_compounds)}，但无降雨证据且轮胎 Agent 推荐 {ctx.tire_compound}",
                          {"tire_compound": ctx.tire_compound,
                           "synth_compounds": sorted(ctx.synth_compounds)})

    return RuleResult("R4", "跨 Agent 配方一致", FAIL, 1.5,
                      f"综合答案推荐 {sorted(ctx.synth_compounds)}，与轮胎 Agent 的 {ctx.tire_compound} 冲突",
                      {"tire_compound": ctx.tire_compound,
                       "synth_compounds": sorted(ctx.synth_compounds)})


def rule_stops_consistency(ctx: _Ctx) -> RuleResult:
    """R5 停站次数与窗口数量一致。

    字符串 pit_window 里的额外区间通常是条件备选或历史均值，不重复计数；
    因此只要求「窗口数量足以支撑声明的停站次数」。
    """
    if ctx.stops is None or not ctx.synth_windows:
        return RuleResult("R5", "停站次数一致", NA, 1.5,
                          "无法解析停站次数或进站窗口")

    need = ctx.stops
    have = ctx.window_count if need == 1 else len(ctx.synth_windows)
    evidence = {"stops": need, "window_count": ctx.window_count,
                "ranges_parsed": len(ctx.synth_windows)}

    if have >= need:
        return RuleResult("R5", "停站次数一致", PASS, 1.5,
                          f"文本声明 {need} 停，窗口可支撑（解析到 {len(ctx.synth_windows)} 个区间）",
                          evidence)
    return RuleResult("R5", "停站次数一致", FAIL, 1.5,
                      f"文本声明 {need} 停，但只解析到 {len(ctx.synth_windows)} 个进站窗口",
                      evidence)


def rule_stint_vs_pit(ctx: _Ctx) -> RuleResult:
    """R6 stint 与首次进站圈一致：轮胎预估撑不到进站圈就是逻辑矛盾。"""
    stint = _as_float(ctx.tire.get("stint_length_estimate"))
    if stint is None or not ctx.tire_window:
        return RuleResult("R6", "stint 与进站圈一致", NA, 1.5,
                          "缺少 stint_length_estimate 或轮胎 Agent 窗口")

    start = ctx.tire_window[0]
    evidence = {"stint_length_estimate": stint, "first_pit_lap": start}

    if stint < start:
        overrun = (start - stint) / max(stint, 1.0)
        msg = f"stint 长度 {int(stint)} 圈短于首次进站圈 {start}（超出 {overrun * 100:.0f}%）"
        if overrun > 0.2:
            return RuleResult("R6", "stint 与进站圈一致", FAIL, 1.5,
                              msg + "，明显超出轮胎预估寿命", evidence)
        return RuleResult("R6", "stint 与进站圈一致", WARN, 1.5,
                          msg + "，略超轮胎预估寿命", evidence)

    if abs(stint - start) > 12:
        return RuleResult("R6", "stint 与进站圈一致", WARN, 1.5,
                          f"stint 长度 {int(stint)} 圈与首次进站圈 {start} 相差较大", evidence)

    return RuleResult("R6", "stint 与进站圈一致", PASS, 1.5,
                      f"stint {int(stint)} 圈与首次进站圈 {start} 相称", evidence)


def rule_degradation_consistency(ctx: _Ctx) -> RuleResult:
    """R11 退化率与 stint 自洽（不计入分数）。

    参考上限沿用项目 tire_tools 的 1.5s 预算（可用圈数 ≈ 1.5 / 退化率），
    但该常数在真实答案上普遍偏紧——校准时 3/3 真实轨迹都触发 warn，
    因此只作提示、不参与评分；待该常数重新审视后再决定是否计分。
    """
    stint = _as_float(ctx.tire.get("stint_length_estimate"))
    compound = ctx.tire_compound
    deg = _as_float(ctx.tire.get(f"degradation_rate_{compound.lower()}")) if compound else None

    if stint is None or deg is None:
        return RuleResult("R11", "退化率与 stint 自洽", NA, 1.0,
                          "缺少 stint_length_estimate 或对应配方的退化率")

    evidence = {"stint_length_estimate": stint, "degradation_rate": deg,
                "compound": compound, "implied_loss_s": round(deg * stint, 3)}

    if deg <= 0:
        return RuleResult("R11", "退化率与 stint 自洽", WARN, 1.0,
                          f"退化率非正: {deg}", evidence)
    if deg > 0.5:
        return RuleResult("R11", "退化率与 stint 自洽", WARN, 1.0,
                          f"退化率异常高: {deg} s/lap", evidence)

    implied_max = MAX_LOSS_PER_LAP / deg
    ratio = stint / implied_max
    evidence["implied_max_stint"] = round(implied_max, 1)
    evidence["stint_ratio"] = round(ratio, 2)

    if ratio > STINT_RATIO_FAIL:
        return RuleResult("R11", "退化率与 stint 自洽", FAIL, 1.0,
                          f"stint {int(stint)} 圈是自身退化率 {deg} s/lap 推算上限 "
                          f"{implied_max:.0f} 圈的 {ratio:.1f} 倍", evidence)
    if ratio > STINT_RATIO_WARN:
        return RuleResult("R11", "退化率与 stint 自洽", WARN, 1.0,
                          f"stint {int(stint)} 圈略超自身退化率 {deg} s/lap 推算的上限 "
                          f"{implied_max:.0f} 圈（{ratio:.2f} 倍）", evidence)
    return RuleResult("R11", "退化率与 stint 自洽", PASS, 1.0,
                      f"stint {int(stint)} 圈在自身退化率推算的上限 {implied_max:.0f} 圈内", evidence)


def rule_rain_handling(ctx: _Ctx) -> RuleResult:
    """R7 降雨与配方一致：有降雨证据必须回应，无降雨证据不得主推雨胎。"""
    if ctx.rain is None:
        return RuleResult("R7", "降雨处理一致", NA, 2.0, "race_data 缺少天气数据")

    wet_compound = ctx.tire_compound in WET_COMPOUNDS if ctx.tire_compound else False
    mentions_wet = bool(ctx.synth_compounds & WET_COMPOUNDS)
    mentions_rain = bool(_RAIN_RE.search(ctx.synth_text))
    evidence = {"rain": ctx.rain, "rain_sessions": ctx.rain_sessions,
                "tire_compound": ctx.tire_compound,
                "mentions_wet_compound": mentions_wet,
                "mentions_rain": mentions_rain}

    if ctx.rain:
        if wet_compound or mentions_wet or mentions_rain:
            return RuleResult("R7", "降雨处理一致", PASS, 2.0,
                              f"降雨证据（{', '.join(ctx.rain_sessions)}）已被回应", evidence)
        return RuleResult("R7", "降雨处理一致", FAIL, 2.0,
                          f"数据显示 {', '.join(ctx.rain_sessions)} 有降雨，但答案既未提降雨也未给雨胎方案",
                          evidence)

    if wet_compound:
        return RuleResult("R7", "降雨处理一致", FAIL, 2.0,
                          f"无降雨证据，却推荐雨胎 {ctx.tire_compound}", evidence)
    if mentions_wet:
        return RuleResult("R7", "降雨处理一致", WARN, 2.0,
                          "无降雨证据，但答案提到雨胎；若是条件预案应写明触发条件", evidence)
    return RuleResult("R7", "降雨处理一致", PASS, 2.0, "无降雨证据，答案未主推雨胎", evidence)


def rule_confidence_calibration(ctx: _Ctx) -> RuleResult:
    """R8 置信度校准：证据越缺失、上下游分歧越大，置信度应越低。"""
    conf_synth = _as_float(ctx.synth.get("confidence"))
    conf_tire = _as_float(ctx.tire.get("confidence"))
    if conf_synth is None:
        return RuleResult("R8", "置信度校准", NA, 1.5, "综合答案缺少 confidence")

    problems: list[str] = []
    warnings: list[str] = []
    evidence = {"confidence_synthesis": conf_synth, "confidence_tire": conf_tire,
                "evidence_blocks": ctx.completeness}

    if not 0.0 <= conf_synth <= 1.0:
        problems.append(f"综合置信度超出 [0,1]: {conf_synth}")
    if ctx.completeness == 0 and conf_synth > 0.6:
        problems.append(f"没有任何证据块（天气/排位/长距离均缺失）却给出 {conf_synth} 的置信度")
    elif ctx.completeness <= 1 and conf_synth > 0.8:
        warnings.append(f"证据块仅 {ctx.completeness}/3 齐全，置信度 {conf_synth} 偏高")
    if conf_tire is not None and conf_tire < 0.5 and conf_synth > 0.8:
        warnings.append(f"轮胎 Agent 置信度仅 {conf_tire}，综合答案却给 {conf_synth}")

    if problems:
        return RuleResult("R8", "置信度校准", FAIL, 1.5, "; ".join(problems), evidence)
    if warnings:
        return RuleResult("R8", "置信度校准", WARN, 1.5, "; ".join(warnings), evidence)
    return RuleResult("R8", "置信度校准", PASS, 1.5,
                      f"置信度 {conf_synth} 与证据完备度 {ctx.completeness}/3 相称", evidence)


def rule_number_provenance(ctx: _Ctx) -> RuleResult:
    """R9 引用数字溯源（不计入分数）：三态判定。

    - 有依据：数字能在工具证据或预加载数据里找到
    - 与证据冲突：证据覆盖了这个字段，但数值对不上
    - 证据缺失：证据里没有这个字段，或数字无法对齐到任何字段

    轨迹没有工具证据时标为「无法核验」，不猜。
    """
    claims = _extract_claims(ctx.synth_text)
    if not claims:
        return RuleResult("R9", "引用数字溯源", NA, 1.0, "答案中没有可核对的小数/百分比/圈速")

    if not ctx.tool_evidence:
        return RuleResult("R9", "引用数字溯源", UNVERIFIABLE, 1.0,
                          f"轨迹没有工具证据，{len(claims)} 个数字无法核验",
                          {"claims": len(claims)})

    classified = [
        _classify_claim(c, ctx.synth_text, ctx.field_index, ctx.evidence_numbers) for c in claims
    ]
    counts = {
        status: sum(1 for c in classified if c["status"] == status)
        for status in (SUPPORTED, CONFLICT, MISSING)
    }
    conflicts = [c for c in classified if c["status"] == CONFLICT]
    missing = [c for c in classified if c["status"] == MISSING]
    evidence = {"claims": len(claims), "counts": counts, "details": classified}

    if conflicts:
        detail = "; ".join(
            f"{c['raw']}（证据 {c.get('field')}={c.get('evidence_values')}）" for c in conflicts[:3]
        )
        return RuleResult("R9", "引用数字溯源", FAIL, 1.0,
                          f"{counts[CONFLICT]}/{len(claims)} 个数字与证据冲突: {detail}",
                          evidence)
    if missing:
        return RuleResult("R9", "引用数字溯源", WARN, 1.0,
                          f"{counts[MISSING]}/{len(claims)} 个数字证据缺失: "
                          + ", ".join(c["raw"] for c in missing[:5]),
                          evidence)
    return RuleResult("R9", "引用数字溯源", PASS, 1.0,
                      f"{len(claims)} 个数字全部有依据", evidence)


_LEAK_RE = re.compile(
    r"实际结果|最终名次|完赛名次|实际完赛|实际名次|真实结果|actual result",
    re.IGNORECASE,
)


def rule_result_leakage(ctx: _Ctx) -> RuleResult:
    """R10 预测污染检查（不计入分数）：答案里出现赛后实际结果，说明预测被赛果污染。"""
    hits = sorted(set(_LEAK_RE.findall(ctx.synth_text)))
    if hits:
        return RuleResult("R10", "预测污染检查", WARN, 1.0,
                          "答案中出现赛后结果字样: " + ", ".join(hits),
                          {"hits": hits})
    return RuleResult("R10", "预测污染检查", PASS, 1.0, "未发现赛后结果泄漏")


RULES = [
    ("R1", "结构完整性", 1.0, True, rule_structure),
    ("R2", "数值合法性", 1.0, True, rule_window_sanity),
    ("R3", "跨 Agent 窗口一致", 2.0, True, rule_cross_agent_window),
    ("R4", "跨 Agent 配方一致", 1.5, True, rule_compound_consistency),
    ("R5", "停站次数一致", 1.5, True, rule_stops_consistency),
    ("R6", "stint 与进站圈一致", 1.5, True, rule_stint_vs_pit),
    ("R7", "降雨处理一致", 2.0, True, rule_rain_handling),
    ("R8", "置信度校准", 1.5, True, rule_confidence_calibration),
    ("R9", "引用数字溯源", 1.0, False, rule_number_provenance),
    ("R10", "预测污染检查", 1.0, False, rule_result_leakage),
    ("R11", "退化率与 stint 自洽", 1.0, False, rule_degradation_consistency),
]

TOTAL_WEIGHT = sum(w for _, _, w, scored, _ in RULES if scored)


# ---------------------------------------------------------------- 入口


def evaluate_trace(trace: dict) -> TraceReport:
    """对单条轨迹计算自洽分（0-100）与可验证覆盖率（0-1）。"""
    ctx = _build_context(trace)
    results: list[RuleResult] = []

    for rule_id, name, weight, scored, func in RULES:
        result = func(ctx)
        result.rule_id = rule_id
        result.name = name
        result.weight = weight
        result.scored = scored
        results.append(result)

    scored_results = [r for r in results if r.scored and r.status != NA]
    scored_weight = sum(r.weight for r in scored_results)
    weighted = sum(r.weight * _STATUS_VALUE[r.status] for r in scored_results)
    score = round(100.0 * weighted / scored_weight, 1) if scored_weight else 0.0
    coverage = round(scored_weight / TOTAL_WEIGHT, 3)

    notes: list[str] = []
    if not ctx.weather:
        notes.append("race_data 缺少 weather，R7 无法判定")
    if not ctx.qualifying:
        notes.append("race_data 缺少 qualifying")
    if not ctx.longruns:
        notes.append("race_data 缺少 practice_longruns")
    if ctx.tool_evidence:
        notes.append(
            f"证据含 {len(ctx.tool_evidence)} 条工具调用记录，R9 区分有依据/与证据冲突/证据缺失"
        )
    else:
        notes.append("轨迹没有工具证据，R9 标为无法核验")

    return TraceReport(
        trace_id=str(trace.get("trace_id", "unknown")),
        score=score,
        coverage=coverage,
        results=results,
        notes=notes,
    )


def evaluate_traces(traces: list[dict]) -> list[TraceReport]:
    return [evaluate_trace(t) for t in traces]


def describe_trace(trace: dict) -> dict:
    """导出评估所依据的关键字段，供人工核对误报。"""
    ctx = _build_context(trace)
    state = trace.get("state") or {}

    weather_summary = {}
    for session, w in ctx.weather.items():
        if isinstance(w, dict):
            weather_summary[session] = {
                "track_temp": w.get("track_temp"),
                "air_temp": w.get("air_temp"),
                "rainfall": bool(w.get("rainfall")),
            }

    return {
        "trace_id": trace.get("trace_id"),
        "driver": state.get("driver"),
        "team": state.get("team"),
        "evidence": {
            "records": len(ctx.tool_evidence),
            "tools": sorted({r.get("tool") for r in ctx.tool_evidence if r.get("tool")}),
            "sources": sorted({r.get("source") for r in ctx.tool_evidence if r.get("source")}),
            "fields": sorted(ctx.field_index),
        },
        "evidence_blocks": {
            "circuit": bool(ctx.race_data.get("circuit")),
            "weather_sessions": list(ctx.weather.keys()),
            "qualifying_rows": len(ctx.qualifying),
            "longrun_sessions": list(ctx.longruns.keys()),
        },
        "rain_sessions": ctx.rain_sessions,
        "weather": weather_summary,
        "tire": {
            "compound": ctx.tire_compound,
            "window": list(ctx.tire_window) if ctx.tire_window else None,
            "stint_length_estimate": ctx.tire.get("stint_length_estimate"),
            "degradation": {
                c: ctx.tire.get(f"degradation_rate_{c.lower()}")
                for c in ("SOFT", "MEDIUM", "HARD")
            },
            "confidence": ctx.tire.get("confidence"),
        },
        "synthesis": {
            "strategy": ctx.synth.get("recommended_strategy"),
            "pit_window": ctx.synth.get("pit_window"),
            "stops_parsed": ctx.stops,
            "primary_window": list(ctx.primary_window) if ctx.primary_window else None,
            "window_count": ctx.window_count,
            "windows_parsed": [list(w) for w in ctx.synth_windows],
            "position": ctx.synth.get("predicted_position"),
            "confidence": ctx.synth.get("confidence"),
            "compounds_mentioned": sorted(ctx.synth_compounds),
        },
    }
