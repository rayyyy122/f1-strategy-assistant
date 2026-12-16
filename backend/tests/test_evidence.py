"""M0-3 回归测试：工具证据采集 + 数字溯源三态。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_evidence.py
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from backend.agents.base import AgentConfig, BaseAgent
from backend.eval import consistency as cons
from backend.memory import evidence as ev
from backend.memory import trace_store
from backend.tools.registry import registry

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


# ---- 1. 证据记录 ----

def test_build_evidence_record():
    print("test_build_evidence_record")
    rec = ev.build_evidence_record(
        agent="race_context",
        tool="get_weather_forecast",
        params={"year": 2026, "round_num": 6},
        result={"track_temp_c": 31.2, "air_temp_c": 24.0},
        called_at="2026-12-16T10:00:00",
    )
    check("记录工具名", rec["tool"] == "get_weather_forecast")
    check("记录来源", rec["source"] == "OpenF1 练习赛天气测量", rec["source"])
    check("记录时间", rec["called_at"] == "2026-12-16T10:00:00")
    check("记录入参", rec["params"] == {"year": 2026, "round_num": 6})
    check("记录结构化结果", rec["result"]["track_temp_c"] == 31.2)

    unknown = ev.build_evidence_record("a", "no_such_tool", {}, {})
    check("未登记工具来源标 unknown", unknown["source"] == ev.UNKNOWN_SOURCE)

    failed = ev.build_evidence_record("a", "get_weather_forecast", {}, {"error": "加载失败"})
    check("工具失败带 error 标记", failed.get("error") == "加载失败")

    big_payload = {"FP2": [{"note": "x" * 200, "i": i} for i in range(100)]}
    big = ev.build_evidence_record("a", "get_practice_longruns", {}, big_payload)
    check("过大结果被压缩并标记", big.get("truncated") is True
          and len(big["result"]["FP2"]) <= ev.MAX_LIST_ITEMS + 1, str(big.get("truncated")))


# ---- 2. Agent 工具循环采集证据 ----

def test_agent_records_tool_evidence():
    print("test_agent_records_tool_evidence")
    registry.register(
        name="_test_evidence_tool",
        description="测试用",
        func=lambda **kwargs: {"track_temp_c": 33.0},
        parameters_schema={"type": "object", "properties": {}},
    )

    class _StubAgent(BaseAgent):
        def __init__(self):
            self.config = AgentConfig(name="race_context", system_prompt="", tools=[])
            self.tool_evidence = []

    agent = _StubAgent()
    tool_calls = [{
        "id": "call_1",
        "function": {"name": "_test_evidence_tool", "arguments": '{"year": 2026}'},
    }]
    messages = asyncio.run(agent._execute_tools(tool_calls, None))

    check("工具消息仍正常返回", len(messages) == 1 and messages[0]["role"] == "tool")
    check("采集到 1 条证据", len(agent.tool_evidence) == 1, str(agent.tool_evidence))
    rec = agent.tool_evidence[0]
    check("证据含 agent/工具/来源/时间", rec["agent"] == "race_context"
          and rec["tool"] == "_test_evidence_tool"
          and rec["source"] == ev.UNKNOWN_SOURCE
          and bool(rec["called_at"]))
    check("证据含结构化结果", rec["result"] == {"track_temp_c": 33.0})


# ---- 3. 轨迹保存 ----

def test_save_trace_writes_evidence():
    print("test_save_trace_writes_evidence")
    original_dir = trace_store.TRACE_DIR
    with tempfile.TemporaryDirectory() as tmp:
        trace_store.TRACE_DIR = Path(tmp)
        try:
            records = [ev.build_evidence_record("race_context", "get_weather_forecast", {}, {"track_temp_c": 31.2})]
            tid = trace_store.save_trace(
                mode="pre_race", season=2026, round_num=6, prompt="p",
                state={}, agent_outputs={}, final_prediction={}, evidence=records,
            )
            saved = json.loads((Path(tmp) / f"{tid}.jsonl").read_text(encoding="utf-8").strip())
        finally:
            trace_store.TRACE_DIR = original_dir

    check("轨迹含证据字段", saved.get("evidence") and len(saved["evidence"]) == 1)
    check("证据含来源与时间", saved["evidence"][0]["source"] and saved["evidence"][0]["called_at"])


def test_collect_evidence_order():
    print("test_collect_evidence_order")

    class _Out:
        def __init__(self, items):
            self.tool_evidence = items

    a = ev.build_evidence_record("a", "get_weather_forecast", {}, {})
    b = ev.build_evidence_record("b", "calc_degradation_curve", {}, {})
    merged = ev.collect_evidence(_Out([a]), None, _Out([b]))
    check("按 Agent 顺序合并", [r["tool"] for r in merged] == ["get_weather_forecast", "calc_degradation_curve"])


# ---- 4. 数字溯源三态 ----

def _trace(reasoning: str, evidence: list[dict] | None = None) -> dict:
    synth = {
        "recommended_strategy": "一停：中性胎起步，第18-22圈换硬胎",
        "pit_window": "第18-22圈",
        "predicted_position": "P2",
        "confidence": 0.7,
        "reasoning": reasoning,
    }
    return {
        "trace_id": "t",
        "state": {"race_data": {}},
        "agent_outputs": {"synthesis": synth},
        "final_prediction": synth,
        "evidence": evidence or [],
    }


def _r9(trace: dict):
    report = cons.evaluate_trace(trace)
    return next(r for r in report.results if r.rule_id == "R9")


def test_provenance_three_states():
    print("test_provenance_three_states")
    weather = ev.build_evidence_record(
        "race_context", "get_weather_forecast", {"year": 2026, "round_num": 6},
        {"track_temp_c": 31.2, "air_temp_c": 24.0}, called_at="2026-12-16T10:00:00",
    )
    deg = ev.build_evidence_record(
        "tire_strategist", "calc_degradation_curve", {"compound": "MEDIUM"},
        {"adjusted_degradation": 0.092}, called_at="2026-12-16T10:01:00",
    )

    # 有依据：赛道温度 31.2、退化率 0.092 都能在工具结果里找到
    ok = _r9(_trace("赛道温度 31.2°C，中性胎退化率 0.092 s/lap", [weather, deg]))
    check("全部有依据 → PASS", ok.status == cons.PASS, f"{ok.status} {ok.detail}")
    check("计数只有 supported", ok.evidence["counts"] == {"supported": 2, "conflict": 0, "missing": 0},
          str(ok.evidence["counts"]))

    # 与证据冲突：答案说 38.5，工具返回 31.2
    conflict = _r9(_trace("赛道温度 38.5°C", [weather]))
    check("数值对不上 → FAIL（与证据冲突）", conflict.status == cons.FAIL, f"{conflict.status} {conflict.detail}")
    detail = conflict.evidence["details"][0]
    check("冲突项标明字段", detail.get("field") == "track_temp", str(detail))
    check("冲突项可定位证据", detail["evidence_refs"][0]["tool"] == "get_weather_forecast"
          and detail["evidence_refs"][0]["source"] == "OpenF1 练习赛天气测量"
          and detail["evidence_refs"][0]["called_at"] == "2026-12-16T10:00:00",
          str(detail.get("evidence_refs")))

    # 证据缺失：答案谈湿度，但没有任何工具返回湿度
    missing = _r9(_trace("湿度 62%", [weather]))
    check("字段无证据 → WARN（证据缺失）", missing.status == cons.WARN, f"{missing.status} {missing.detail}")
    check("缺失项说明原因", "humidity" in missing.evidence["details"][0].get("reason", ""),
          str(missing.evidence["details"][0]))

    # 无法对齐字段且数字不在证据里 → 证据缺失
    loose = _r9(_trace("预计总用时 1:32:45.123", [weather]))
    check("无法对齐字段 → 证据缺失", loose.evidence["counts"]["missing"] == 1, str(loose.evidence["counts"]))

    # 上游 Agent 输出不再算证据：tire_strategist 说了 0.092，但工具没返回过
    synth_only = _trace("中性胎退化率 0.092 s/lap", [weather])
    synth_only["agent_outputs"]["tire_strategist"] = {"degradation_rate_medium": 0.092}
    no_tool = _r9(synth_only)
    check("上游 Agent 输出不算证据", no_tool.evidence["counts"]["missing"] == 1, str(no_tool.evidence["counts"]))


def test_old_trace_unverifiable():
    print("test_old_trace_unverifiable")
    old = _trace("赛道温度 31.2°C，退化率 0.092 s/lap")
    del old["evidence"]  # 旧轨迹没有这个字段
    r9 = _r9(old)
    check("旧轨迹标为无法核验", r9.status == cons.UNVERIFIABLE, f"{r9.status} {r9.detail}")

    empty = _r9(_trace("赛道温度 31.2°C", []))
    check("证据为空同样无法核验", empty.status == cons.UNVERIFIABLE, empty.status)

    no_claims = _r9(_trace("策略稳健", [ev.build_evidence_record("a", "get_weather_forecast", {}, {})]))
    check("没有可核对数字 → NA", no_claims.status == cons.NA, no_claims.status)


# ---- 5. 编排器把各 Agent 的工具证据写进轨迹 ----

def test_orchestrator_passes_evidence_to_trace():
    print("test_orchestrator_passes_evidence_to_trace")
    from backend.agents.base import AgentOutput
    from backend.harness import orchestrator as orch
    from backend.memory.manager import MemoryManager
    from backend.models.schemas import Intent

    records = {
        "race_context": [ev.build_evidence_record("race_context", "get_weather_forecast", {}, {"track_temp_c": 31.2})],
        "tire_strategist": [ev.build_evidence_record("tire_strategist", "calc_degradation_curve", {}, {"adjusted_degradation": 0.092})],
        "competitor_analyst": [],
        "synthesis": [],
    }

    class _Stub:
        def __init__(self, name):
            self.name = name

        async def run(self, context, event_queue=None, force_first_tool_call=None):
            return AgentOutput(agent_name=self.name, data={}, tool_evidence=records[self.name])

    captured: dict = {}

    async def fake_load(season, round_num):
        return {}

    def fake_save(**kwargs):
        captured.update(kwargs)
        return "trace_x"

    original = (orch.AGENT_FACTORIES, orch._load_race_data, orch.save_trace)
    orch.AGENT_FACTORIES = {name: (lambda n=name: _Stub(n)) for name in records}
    orch._load_race_data, orch.save_trace = fake_load, fake_save
    try:
        async def run():
            async for _ in orch._run_pre_race(
                Intent(mode="pre_race", season=2026, round=6, team="Ferrari", driver="Charles Leclerc"),
                "分析 2026 摩纳哥", asyncio.Queue(), MemoryManager(),
            ):
                pass

        asyncio.run(run())
    finally:
        orch.AGENT_FACTORIES, orch._load_race_data, orch.save_trace = original

    passed = captured.get("evidence") or []
    check("轨迹拿到工具证据", [r["tool"] for r in passed] == ["get_weather_forecast", "calc_degradation_curve"],
          str([r.get("tool") for r in passed]))


if __name__ == "__main__":
    test_build_evidence_record()
    test_agent_records_tool_evidence()
    test_save_trace_writes_evidence()
    test_collect_evidence_order()
    test_provenance_three_states()
    test_old_trace_unverifiable()
    test_orchestrator_passes_evidence_to_trace()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} 项失败：")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("全部通过")
