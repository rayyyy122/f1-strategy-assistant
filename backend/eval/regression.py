"""回归集运行器 —— 用固定输入与固定数据跑 harness，检查结构与上下文行为。

两个运行级别：

- structural（默认）：路由结果、Agent 输出、工具证据都取用例里的固定值，
  不调用 LLM、不访问网络，结果完全确定。用来守住编排逻辑：场次继承、切站清理、
  记忆生命周期、工具证据落盘、事件序列、禁止出现的内容。
- full：只固定数据源（赛历、比赛数据、实际结果），路由与 Agent 走真实 LLM，
  用来检查答案质量。会消耗 token，结果随模型波动。

structural 不验证模型生成的答案质量：它只验证固定答案能原样穿过管线，
以及禁止出现的内容确实没有出现。答案质量由 full 级别负责。

用例文件：backend/eval/cases/regression_cases.json
运行：    PYTHONPATH=$PWD python -m backend.scripts.regression_run
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..agents.base import AgentOutput
from ..data import jolpica_client
from ..harness import orchestrator as orch
from ..harness.logger import token_tracker
from ..memory import trace_store
from ..memory.evidence import build_evidence_record
from ..memory.manager import MemoryManager
from ..models.schemas import Intent
from ..tools import strategy_tools, team_driver_tools

CASES_PATH = Path(__file__).parent / "cases" / "regression_cases.json"
FULL_EXPECT_PATH = Path(__file__).parent / "cases" / "regression_full_expectations.json"

LEVEL_STRUCTURAL = "structural"
LEVEL_FULL = "full"

# 进站窗口：第20-24圈 / 20-24圈 / 第20至24圈 等写法都算
_PIT_WINDOW_RE = re.compile(r"第?\s*(\d{1,2})\s*[-–—~至到]\s*(\d{1,2})\s*圈")

REQUIRED_CASE_FIELDS = ("id", "category", "description", "turns")
REQUIRED_TURN_FIELDS = ("prompt", "expect")


# ---------------------------------------------------------------- 固定替身


class _StubAgent:
    """按用例固定输出作答的 Agent，并像真实 Agent 一样往队列推送文本。"""

    def __init__(self, name: str, spec: dict, sink: dict | None = None):
        self.name = name
        self.spec = spec or {}
        self.sink = sink if sink is not None else {}

    async def run(self, context, event_queue=None, force_first_tool_call=None):
        self.sink[self.name] = context
        text = self.spec.get("text", "")
        if event_queue is not None and text:
            try:
                event_queue.put_nowait({"type": "agent_text", "agent": self.name, "delta": text})
            except asyncio.QueueFull:
                pass
        evidence = [
            build_evidence_record(self.name, e["tool"], e.get("params", {}), e.get("result", {}))
            for e in self.spec.get("evidence", [])
        ]
        return AgentOutput(
            agent_name=self.name,
            data=self.spec.get("data", {}),
            raw_text=text,
            tool_evidence=evidence,
        )


@dataclass
class _Sandbox:
    """一个用例运行期间装上的固定替身，结束时原样恢复。"""

    fixtures: dict
    level: str
    trace_dir: Path
    contexts: dict = field(default_factory=dict)  # 本轮各 Agent 收到的 context
    router_calls: list = field(default_factory=list)  # 本轮真实路由器的判定结果
    _saved: list[tuple[Any, str, Any]] = field(default_factory=list)

    def _patch(self, obj, attr: str, value):
        self._saved.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def restore(self):
        for obj, attr, value in reversed(self._saved):
            setattr(obj, attr, value)
        self._saved.clear()

    def install(self, turn: dict):
        data = turn.get("data") or {}

        # 数据源固定（两个级别都固定）
        schedule = self.fixtures.get(data.get("schedule", ""), [])
        race_data = self.fixtures.get(data.get("race_data", ""), {})
        actual = self.fixtures.get(data.get("actual", ""), {})
        teams = self.fixtures.get(data.get("teams", ""), {})
        rosters = self.fixtures.get(data.get("rosters", ""), {})

        async def fake_schedule(season, *args, **kwargs):
            return schedule

        async def fake_load_race_data(season, round_num):
            return race_data

        async def fake_actual(season, round_num):
            return actual

        async def fake_teams(season):
            return teams

        async def fake_lookup_team(team, season):
            return rosters.get(team, {"found": False, "drivers": []})

        self._patch(jolpica_client, "get_season_schedule", fake_schedule)
        self._patch(orch, "_load_race_data", fake_load_race_data)
        self._patch(strategy_tools, "_load_actual_race_result", fake_actual)
        self._patch(team_driver_tools, "_list_season_teams", fake_teams)
        self._patch(team_driver_tools, "_lookup_team", fake_lookup_team)
        self._patch(trace_store, "TRACE_DIR", self.trace_dir)

        if self.level != LEVEL_STRUCTURAL:
            # full：路由走真实 LLM，只记录每轮判定结果，供逐轮核对路由。
            # 替身要到用例结束才还原，所以每轮都从最初记下的真实函数重新包一层，
            # 否则会层层套娃、同一轮记出多条相同条目。
            if getattr(self, "_real_route", None) is None:
                self._real_route = orch.route_intent
            real_route = self._real_route
            self.router_calls = []

            async def recording_route(prompt, history=None, **kwargs):
                intent = await real_route(prompt, history, **kwargs)
                self.router_calls.append({
                    "mode": intent.mode,
                    "season": intent.season,
                    "round": intent.round,
                    "rule": (intent.params or {}).get("rule"),
                })
                return intent

            self._patch(orch, "route_intent", recording_route)
            return

        # structural：路由与 Agent 也固定
        intent_spec = turn.get("router_intent") or {}

        async def fake_route(prompt, history=None, **kwargs):
            return Intent(**intent_spec)

        agent_set = self.fixtures.get(turn.get("agents", ""), {})
        self.contexts = {}
        factories = {}
        for name in ("race_context", "tire_strategist", "competitor_analyst", "synthesis", "intake"):
            spec = agent_set.get(name, {})
            factories[name] = (lambda n=name, s=spec: _StubAgent(n, s, self.contexts))

        self._patch(orch, "route_intent", fake_route)
        self._patch(orch, "AGENT_FACTORIES", factories)


# ---------------------------------------------------------------- 运行与检查


def load_cases(path: Path | None = None) -> dict:
    path = path or CASES_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def validate_cases(bundle: dict) -> list[str]:
    """用例文件结构校验，返回问题列表（空表示通过）。"""
    problems: list[str] = []
    cases = bundle.get("cases") or []
    if not cases:
        problems.append("用例文件里没有 cases")
    seen: set[str] = set()
    for case in cases:
        cid = case.get("id", "<无 id>")
        for field_name in REQUIRED_CASE_FIELDS:
            if not case.get(field_name):
                problems.append(f"{cid}: 缺少 {field_name}")
        if cid in seen:
            problems.append(f"{cid}: id 重复")
        seen.add(cid)
        turns = case.get("turns") or []
        if not turns:
            problems.append(f"{cid}: 没有 turns")
        for i, turn in enumerate(turns, 1):
            for field_name in REQUIRED_TURN_FIELDS:
                if field_name not in turn:
                    problems.append(f"{cid} 第{i}轮: 缺少 {field_name}")
            expect = turn.get("expect") or {}
            if "key_points" not in expect:
                problems.append(f"{cid} 第{i}轮: expect 缺少 key_points")
            if "forbidden" not in expect:
                problems.append(f"{cid} 第{i}轮: expect 缺少 forbidden")
    return problems


def load_full_expectations(path: Path | None = None) -> dict:
    """full 级内容预期：{case_id: [每轮一个 {key_points, forbidden, pit_window_range?}]}。

    structural 的 key_points/forbidden 断言「固定答案原样穿过管线」；
    full 跑真实模型，那套断言不成立，改用这里单独维护的契约。
    """
    path = path or FULL_EXPECT_PATH
    if not path.exists():
        return {}
    bundle = json.loads(path.read_text(encoding="utf-8"))
    return bundle.get("cases") or {}


def validate_full_expectations(bundle: dict, full: dict) -> list[str]:
    """full 级预期必须覆盖每条用例的每一轮，且正则可编译。"""
    problems: list[str] = []
    for case in bundle.get("cases") or []:
        cid = case.get("id", "<无 id>")
        entries = full.get(cid)
        if not isinstance(entries, list):
            problems.append(f"{cid}: 缺少 full 级预期")
            continue
        turns = case.get("turns") or []
        if len(entries) != len(turns):
            problems.append(f"{cid}: full 级预期 {len(entries)} 条，用例有 {len(turns)} 轮")
        for i, entry in enumerate(entries, 1):
            if not isinstance(entry, dict):
                problems.append(f"{cid} 第{i}轮: full 级预期不是对象")
                continue
            for field_name in ("key_points", "forbidden"):
                if not isinstance(entry.get(field_name), list):
                    problems.append(f"{cid} 第{i}轮: full 级预期缺少 {field_name}")
            patterns = list(entry.get("key_points") or []) + list(entry.get("forbidden") or [])
            for pattern in patterns:
                try:
                    re.compile(pattern)
                except re.error as e:
                    problems.append(f"{cid} 第{i}轮: 正则 /{pattern}/ 无法编译：{e}")
            window = entry.get("pit_window_range")
            if window is not None:
                ok = (
                    isinstance(window, list) and len(window) == 2
                    and all(isinstance(v, int) for v in window) and window[0] <= window[1]
                )
                if not ok:
                    problems.append(f"{cid} 第{i}轮: pit_window_range 必须是 [下限, 上限] 两个整数")
    return problems


def _answer_text(events: list[dict]) -> str:
    """用户看得到的答案文本：流式文本 + 策略/对比卡片内容。

    流式分片按原样拼接（真实 Agent 的分片可能只有一两个字，
    用分隔符拼会把正文切碎，正则要点就再也匹配不上）。
    """
    streamed: list[str] = []
    cards: list[str] = []
    for ev in events:
        if ev.get("type") == "agent_text":
            streamed.append(str(ev.get("delta", "")))
        elif ev.get("type") in ("strategy_card", "comparison_card"):
            payload = ev.get("strategy") or ev.get("comparison") or {}
            cards.append(json.dumps(payload, ensure_ascii=False, default=str))
    return "".join(streamed) + ("\n" + "\n".join(cards) if cards else "")


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _check_turn(
    turn: dict,
    events: list[dict],
    memory: MemoryManager,
    trace_dir: Path,
    contexts: dict | None = None,
    level: str = LEVEL_STRUCTURAL,
    full_expect: dict | None = None,
) -> list[dict]:
    expect = turn.get("expect") or {}
    contexts = contexts or {}
    checks: list[dict] = []

    types = [ev.get("type") for ev in events]
    for t in expect.get("events", []):
        checks.append(_check(f"出现事件 {t}", t in types, str(sorted(set(types)))))
    for t in expect.get("absent_events", []):
        checks.append(_check(f"不出现事件 {t}", t not in types))

    errors = [ev.get("message") for ev in events if ev.get("type") == "error"]
    checks.append(_check("无 error 事件", not errors, "; ".join(str(e) for e in errors)))

    if "confirmed_race" in expect:
        want = expect["confirmed_race"]
        got = memory.get_confirmed_race()
        if want is None:
            checks.append(_check("未确认场次", got is None, str(got)))
        else:
            ok = bool(got) and (got["season"], got["round"]) == (want["season"], want["round"])
            checks.append(_check(
                f"已确认场次 {want['season']} R{want['round']}", ok, str(got)
            ))

    if "synthesis_contains" in expect:
        # 上一轮的策略分析是否还在（复盘总结、快问答案都不应覆盖它）
        synth = memory.working.agent_outputs.get("synthesis")
        data = getattr(synth, "data", synth) or {}
        if level == LEVEL_FULL:
            # 真实模型不保证写出固定字样，只判定上一轮分析没被覆盖
            checks.append(_check(
                "工作记忆里的综合分析仍在（非空）",
                bool(data),
                str(type(data).__name__),
            ))
        else:
            text = json.dumps(data, ensure_ascii=False, default=str)
            checks.append(_check(
                f"工作记忆里的综合分析含 /{expect['synthesis_contains']}/",
                expect["synthesis_contains"] in text,
                text[:80],
            ))

    if expect.get("degraded_context"):
        if level == LEVEL_FULL:
            # full 级不替换 Agent，观测不到 Agent 入参；这一项只对 structural 有效
            checks.append(_check(
                "（full 级跳过）降级回答带不编造约束",
                True,
                "full 级不替换 Agent，无法观测 Agent 入参",
            ))
        else:
            # 无结构化结果时，Agent 必须收到「不要编造」的约束
            task = str((contexts.get("race_context") or {}).get("task", ""))
            checks.append(_check(
                "降级回答带不编造约束",
                "不要编造" in task and "重新做一次赛前分析" in task,
                task[-60:],
            ))

    if "has_analysis" in expect:
        checks.append(_check(
            f"has_analysis={expect['has_analysis']}",
            memory.has_analysis() == expect["has_analysis"],
            str(memory.has_analysis()),
        ))

    if "turn_kind" in expect:
        checks.append(_check(
            f"回合类型 {expect['turn_kind']}", memory.turn == expect["turn_kind"], memory.turn
        ))

    if "trace_evidence_min" in expect:
        traces = sorted(trace_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
        evidence: list[dict] = []
        if traces:
            record = json.loads(traces[-1].read_text(encoding="utf-8").strip().splitlines()[-1])
            evidence = record.get("evidence") or []
        complete = all(r.get("tool") and r.get("source") and r.get("called_at") for r in evidence)
        checks.append(_check(
            f"轨迹证据 ≥ {expect['trace_evidence_min']} 条且字段齐全",
            len(evidence) >= expect["trace_evidence_min"] and complete,
            f"{len(evidence)} 条",
        ))

    text = _answer_text(events)

    if level == LEVEL_FULL:
        content = full_expect
        if content is None:
            # 没有 full 级契约就不算通过，避免「没写预期 = 全部通过」
            checks.append(_check(
                "缺少 full 级内容预期",
                False,
                f"{FULL_EXPECT_PATH.name} 里没有这一轮",
            ))
    else:
        content = expect

    if content is not None:
        for point in content.get("key_points", []):
            hit = re.search(point, text) is not None
            checks.append(_check(f"要点 /{point}/", hit))
        for bad in content.get("forbidden", []):
            hit = re.search(bad, text)
            checks.append(_check(f"禁止 /{bad}/", hit is None, hit.group(0) if hit else ""))
        window = content.get("pit_window_range")
        if window:
            lo, hi = window
            found = [(int(a), int(b)) for a, b in _PIT_WINDOW_RE.findall(text)]
            ok = any(lo <= a <= hi and lo <= b <= hi and a <= b for a, b in found)
            checks.append(_check(
                f"进站窗口落在第 {lo}-{hi} 圈",
                ok,
                f"答案里的窗口：{found[:6]}",
            ))

    return checks


def run_case(
    case: dict,
    fixtures: dict,
    level: str = LEVEL_STRUCTURAL,
    full_expectations: dict | None = None,
) -> dict:
    """运行一条用例（可能多轮），返回结果。"""
    memory = MemoryManager()
    history: list[dict] = []
    turn_results: list[dict] = []
    start_in, start_out = token_tracker.total_input, token_tracker.total_output

    with tempfile.TemporaryDirectory() as tmp:
        trace_dir = Path(tmp)
        sandbox = _Sandbox(fixtures=fixtures, level=level, trace_dir=trace_dir)
        try:
            for index, turn in enumerate(case["turns"], 1):
                if turn.get("reset_memory"):
                    # 模拟服务重启：进程内工作记忆清空，只剩前端带来的历史
                    memory = MemoryManager()

                sandbox.install(turn)
                events: list[dict] = []

                async def _run(prompt=turn["prompt"], hist=list(history), mem=memory):
                    # 用例模拟同一位用户：轨迹带固定归属，赛后复盘才能找到本用例上一轮存的预测
                    async for ev in orch.handle_prompt(prompt, hist, mem, owner_id="eval"):
                        events.append(ev)

                asyncio.run(_run())
                entry = None
                if level == LEVEL_FULL:
                    entries = (full_expectations or {}).get(case["id"]) or []
                    entry = entries[index - 1] if index <= len(entries) else None
                checks = _check_turn(
                    turn, events, memory, trace_dir, sandbox.contexts,
                    level=level, full_expect=entry,
                )
                answer_text = _answer_text(events)
                turn_results.append({
                    "turn": index,
                    "prompt": turn["prompt"],
                    "passed": all(c["ok"] for c in checks),
                    "checks": checks,
                    "router": list(sandbox.router_calls),
                    "answer_chars": len(answer_text),
                    "answer_excerpt": answer_text[:1500],
                })

                answer = "".join(str(ev.get("delta", "")) for ev in events if ev.get("type") == "agent_text")
                history.append({"role": "user", "content": turn["prompt"]})
                history.append({"role": "agent", "content": answer})
                history = history[-10:]  # 与前端一致：只带最近 10 条
        finally:
            sandbox.restore()

    return {
        "id": case["id"],
        "category": case.get("category", ""),
        "description": case.get("description", ""),
        "passed": all(t["passed"] for t in turn_results),
        "turns": turn_results,
        # full 级在子进程里跑，父进程统计不到这里的 token，所以随用例结果一起上报
        "tokens": {
            "input": token_tracker.total_input - start_in,
            "output": token_tracker.total_output - start_out,
        },
    }


def check_scoring_determinism() -> dict:
    """同一份固定轨迹重复评分，结果必须完全一致。"""
    from .consistency import evaluate_trace

    fixture = Path(__file__).parent / "fixtures" / "monaco_2024_consistent.jsonl"
    if not fixture.exists():
        return {"ok": False, "detail": f"缺少固定轨迹 {fixture}"}
    trace = json.loads(fixture.read_text(encoding="utf-8").strip())
    first = evaluate_trace(trace).to_dict()
    second = evaluate_trace(trace).to_dict()
    return {"ok": first == second, "detail": "重复评分一致" if first == second else "两次评分结果不同"}


def run_all(
    path: Path | None = None,
    level: str = LEVEL_STRUCTURAL,
    only: list[str] | None = None,
    full_expect_path: Path | None = None,
) -> dict:
    bundle = load_cases(path)
    problems = validate_cases(bundle)
    fixtures = bundle.get("fixtures") or {}
    cases = bundle.get("cases") or []
    if only:
        cases = [c for c in cases if c["id"] in only]

    full_expectations = load_full_expectations(full_expect_path) if level == LEVEL_FULL else None
    full_problems = (
        validate_full_expectations(bundle, full_expectations or {}) if level == LEVEL_FULL else []
    )

    results = [
        run_case(case, fixtures, level, full_expectations)
        for case in cases
    ]
    categories: dict[str, int] = {}
    for case in cases:
        categories[case.get("category", "未分类")] = categories.get(case.get("category", "未分类"), 0) + 1

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "level": level,
        "cases_path": str(path or CASES_PATH),
        "validation_problems": problems,
        "full_expect_problems": full_problems,
        "total": len(results),
        "passed": sum(1 for r in results if r["passed"]),
        "failed": sum(1 for r in results if not r["passed"]),
        "categories": categories,
        "scoring_determinism": check_scoring_determinism(),
        "cases": results,
    }
