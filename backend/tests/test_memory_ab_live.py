"""M1-5b 回归测试：真实模型对照评估里确定性的部分（不联网、不调模型）。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_memory_ab_live.py
"""

import asyncio
import os
import sys

from backend.eval import memory_ab_live as live
from backend.memory import correction_intake
from backend.memory import long_term_store as store

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def test_scenarios_cover_required_topics():
    print("test_scenarios_cover_required_topics")
    topics = {s.topic for s in live.SCENARIOS}
    check("覆盖五类场景", topics == set(live.REQUIRED_TOPICS), str(topics))
    for scenario in live.SCENARIOS:
        checked = [t for t in scenario.turns if t.check]
        check(f"{scenario.id}：只有最后一轮被核对",
              len(checked) == 1 and scenario.turns[-1].check, str(scenario.turns))
        check(f"{scenario.id}：核对轮在新会话", checked[0].session != scenario.turns[0].session)
        check(f"{scenario.id}：有判分标准", bool(scenario.question))


def test_parse_verdict():
    print("test_parse_verdict")
    plain = live._parse_verdict('{"verdict": true, "reason": "按定义回答"}')
    check("解析普通 JSON", plain["verdict"] is True and plain["error"] is None, str(plain))
    fenced = live._parse_verdict('```json\n{"verdict": false, "reason": "没提"}\n```')
    check("解析代码块包裹的 JSON", fenced["verdict"] is False and fenced["error"] is None, str(fenced))
    broken = live._parse_verdict("这不是 JSON")
    check("没有 JSON 时不判", broken["verdict"] is None and bool(broken["error"]), str(broken))
    non_bool = live._parse_verdict('{"verdict": "yes"}')
    check("verdict 不是布尔时不判", non_bool["verdict"] is None and bool(non_bool["error"]), str(non_bool))


def test_recording_agent_delegates():
    print("test_recording_agent_delegates")

    class _Inner:
        def __init__(self):
            self.calls = []

        async def run(self, context, event_queue=None, force_first_tool_call=None):
            self.calls.append((context, event_queue, force_first_tool_call))
            return "done"

    inner = _Inner()
    sink: dict = {}
    agent = live._RecordingAgent(inner, sink)
    result = asyncio.run(agent.run(
        {"memory_block": "块", "turn_directives": "指令", "task": "t"}, None, force_first_tool_call=True
    ))
    check("原样委托", result == "done" and inner.calls[0][2] is True, str(inner.calls))
    check("记录注入块", sink["blocks"] == ["块"], str(sink))
    check("记录本轮指代指令", sink["directives"] == ["指令"], str(sink))


def test_isolated_restores_environment():
    print("test_isolated_restores_environment")
    original_db = store.DB_PATH
    original_env = os.environ.get("F1_MEMORY_LONG_TERM")
    # 生产库路径不该被这个测试碰到：记下它原本是否存在
    existed = original_db.exists()
    stamp = original_db.stat().st_mtime_ns if existed else None
    with live._isolated(True):
        check("开关打开", os.environ["F1_MEMORY_LONG_TERM"] == "on")
        check("临时库", store.DB_PATH != original_db)
        store.add_memory(live.ALICE, "红牛", "Racing Bulls", kind=store.KIND_PREFERENCE,
                         status=store.STATUS_ACTIVE, source=store.SOURCE_USER_EXPLICIT, attribute="指代")
        check("写入落在临时库", len(store.list_memories(live.ALICE)) == 1)
    check("路径恢复", store.DB_PATH == original_db)
    check("开关恢复", os.environ.get("F1_MEMORY_LONG_TERM") == original_env)
    check("没有创建生产库", original_db.exists() == existed)
    if existed:
        check("生产库未被改动", original_db.stat().st_mtime_ns == stamp)


def _fake_turn(prompt, session, timeout):
    block = ""
    directive = ""
    if "哪支车队" in prompt and "Racing Bulls" in prompt:   # 临时覆盖的核对轮：长期值仍在注入块里
        block = "## 用户长期记忆\n- 「红牛」的指代 = Red Bull Racing"
        directive = "## 本轮用户明确指定的指代（仅本次有效）\n- 「红牛」指 Racing Bulls"
    return {
        "prompt": prompt, "session": session, "route": {"mode": "quick_question"},
        "agents": ["race_context"], "block": block, "directive": directive, "answer": "回答",
        "tokens": {"input": 10, "output": 5}, "latency_s": 1.0, "error": None,
    }


def test_run_scenario_bookkeeping():
    print("test_run_scenario_bookkeeping")
    calls = {"revoke": 0}

    def fake_judge(question, answer):
        return {"verdict": True, "reason": "符合", "error": None, "tokens": {"input": 3, "output": 1}}

    def fake_revoke():
        calls["revoke"] += 1
        return {"revoked": 1}

    originals = (live._run_turn, live.judge, live._revoke_saved_alias)
    live._run_turn, live.judge, live._revoke_saved_alias = _fake_turn, fake_judge, fake_revoke
    try:
        by_id = {s.id: s for s in live.SCENARIOS}
        on = live.run_scenario(by_id["cross_session_alias"], True)
        off = live.run_scenario(by_id["cross_session_alias"], False)
        revoked = live.run_scenario(by_id["ask_after_revoke"], True)
        overridden = live.run_scenario(by_id["temporary_override"], True)
        revoke_before = calls["revoke"]
        report = live.run_live()
    finally:
        live._run_turn, live.judge, live._revoke_saved_alias = originals

    check("开启：没注入就不算检索命中",
          on["retrieval"]["hit"] is False and on["retrieval"]["block_injected"] is False, str(on["retrieval"]))
    check("开启：判分符合预期才算回答正确", on["check"]["answer_correct"] is True, str(on["check"]))
    check("关闭：按基线预期判定",
          off["check"]["expected"] is False and off["check"]["answer_correct"] is False, str(off["check"]))
    check("单独跑的场景里只有撤销场景调用撤销", revoke_before == 1, str(revoke_before))
    check("全量两臂各撤销一次", calls["revoke"] == revoke_before + 2, str(calls["revoke"]))
    check("撤销后注入块为空算命中", revoked["retrieval"]["hit"] is True, str(revoked["retrieval"]))
    check("临时覆盖：长期值仍在注入块里就不算命中",
          overridden["retrieval"]["hit"] is False and overridden["retrieval"]["block_injected"] is True,
          str(overridden["retrieval"]))
    check("临时覆盖：本轮指代指令命中",
          overridden["directive"]["hit"] is True and overridden["directive"]["injected"] is True,
          str(overridden["directive"]))
    check("不要求指代指令的场景不核对", on["directive"] == {}, str(on["directive"]))
    check("token 与耗时汇总",
          on["tokens"]["input"] == 20 and on["tokens"]["judge_input"] == 3 and on["latency_s"] == 2.0,
          str(on["tokens"]))
    check("只留摘录",
          "answer" not in on["turns"][0] and "answer_excerpt" in on["turns"][0], str(on["turns"][0].keys()))
    check("对照表覆盖全部场景", len(report["comparison"]) == len(live.SCENARIOS), str(report["comparison"]))
    check("两臂都有结果", set(report["arms"]) == {"off", "on"}, str(report["arms"].keys()))


def test_temporary_override_scenario_gets_directive():
    print("test_temporary_override_scenario_gets_directive")
    scenario = next(s for s in live.SCENARIOS if s.id == "temporary_override")
    check("临时覆盖场景要求本轮指代指令", bool(scenario.directive_contains), str(scenario))
    directive = correction_intake.render_turn_directive(scenario.turns[-1].prompt)
    check("核对轮确实产出指代指令", scenario.directive_contains in directive, directive)
    for other in live.SCENARIOS:
        if other.id != "temporary_override":
            check(f"{other.id}：不要求指代指令", other.directive_contains == "")


TESTS = (
    test_scenarios_cover_required_topics,
    test_parse_verdict,
    test_recording_agent_delegates,
    test_isolated_restores_environment,
    test_run_scenario_bookkeeping,
    test_temporary_override_scenario_gets_directive,
)


def main() -> int:
    for fn in TESTS:
        fn()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} 项失败：")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
