"""M1-4f 回归测试：聊天里的明确纠正 → 长期记忆写入，以及服务端事实核验。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_correction_intake.py
"""

import asyncio
import os
import sys
import tempfile
import types
from pathlib import Path

from backend.agents.base import AgentOutput
from backend.harness import orchestrator as orch
from backend.memory import correction_intake
from backend.memory import fact_verifier
from backend.memory import long_term_store as store
from backend.memory import retrieval
from backend.memory.manager import MemoryManager
from backend.models.schemas import Intent

FAILURES: list[str] = []

ALICE = "client_alice"
BOB = "client_bob"
ACTIVE = store.STATUS_ACTIVE


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}")


class _FakeClient:
    def __init__(self, content=None, error=None):
        self.content, self.error = content, error
        self.calls = 0
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        message = types.SimpleNamespace(content=self.content)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=message)],
            usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=20),
        )


def run_detect(prompt, client=None):
    original = correction_intake.get_client
    if client is not None:
        correction_intake.get_client = lambda: client
    try:
        return asyncio.run(correction_intake.detect(prompt)), client
    finally:
        correction_intake.get_client = original


# ---- 1. 规则识别 ----

def test_rule_detection():
    print("test_rule_detection")
    permanent, _ = run_detect("以后我说红牛，指的是 Red Bull Racing")
    check("识别永久纠正",
          permanent is not None and permanent.entity == "红牛"
          and permanent.value == "Red Bull Racing" and permanent.attribute == "指代"
          and permanent.intent == correction_intake.PERMANENT
          and permanent.kind == "preference" and permanent.source == "rule",
          str(permanent))

    temporary, _ = run_detect("这次红牛指 Racing Bulls")
    check("识别临时指令",
          temporary is not None and temporary.intent == correction_intake.TEMPORARY, str(temporary))

    unknown, _ = run_detect("红牛指 Racing Bulls")
    check("识别意图不明",
          unknown is not None and unknown.intent == correction_intake.UNKNOWN, str(unknown))

    scoped, _ = run_detect("2026 年以后红牛指 Red Bull Racing")
    check("抽取赛季范围", scoped is not None and scoped.scope.get("season") == 2026, str(scoped))

    check("提问不算纠正", run_detect("红牛指的是谁？")[0] is None)
    check("分析请求不算纠正", run_detect("分析 2026 摩纳哥大奖赛的轮胎策略")[0] is None)
    check("闲聊不算纠正", run_detect("今天天气不错")[0] is None)


# ---- 2. 模型兜底 ----

def test_model_fallback():
    print("test_model_fallback")
    client = _FakeClient('{"is_correction": true, "entity": "Monaco Grand Prix", '
                         '"attribute": "round", "value": "6", "kind": "fact", '
                         '"intent": "permanent", "scope": {"season": 2026}}')
    correction, used = run_detect("2026 摩纳哥其实是第 6 站", client)
    check("规则判不出时交给模型", used.calls == 1 and correction is not None, str(correction))
    check("模型抽出的字段可用",
          correction is not None and correction.kind == "fact"
          and correction.attribute == "round" and correction.scope == {"season": 2026},
          str(correction))

    not_correction, used = run_detect("红牛是不是很强", _FakeClient('{"is_correction": false}'))
    check("模型说不是纠正就不处理", not_correction is None and used.calls == 1)

    broken, _ = run_detect("红牛是不是很强", _FakeClient("这不是 JSON"))
    check("模型返回无效 JSON 时不处理", broken is None)

    failed, _ = run_detect("红牛是不是很强", _FakeClient(error=RuntimeError("超时")))
    check("模型失败时按普通对话处理", failed is None)

    no_model, used = run_detect("分析 2026 摩纳哥", _FakeClient('{"is_correction": true}'))
    check("不像纠正时不调用模型", no_model is None and used.calls == 0)


# ---- 3. 聊天写入端到端 ----

class _StubAgent:
    async def run(self, context, event_queue=None, force_first_tool_call=None):
        return AgentOutput(agent_name="race_context", data={}, raw_text="ok", tool_evidence=[])


def _chat(prompt, owner_id=ALICE, session_id="sess_chat", memory=None):
    """跑一次聊天；路由与 Agent 都换成替身，避免测试真的调用模型。"""
    events: list[dict] = []

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="quick_question")

    original = (orch.route_intent, orch.AGENT_FACTORIES)
    orch.route_intent = fake_route
    orch.AGENT_FACTORIES = {"race_context": lambda: _StubAgent()}
    try:
        async def run():
            async for ev in orch.handle_prompt(prompt, [], memory or MemoryManager(),
                                               owner_id=owner_id, session_id=session_id):
                events.append(ev)

        asyncio.run(run())
    finally:
        orch.route_intent, orch.AGENT_FACTORIES = original

    text = "".join(str(e.get("delta", "")) for e in events if e.get("type") == "agent_text")
    agents = {e.get("agent") for e in events if e.get("type") == "agent_start"}
    return text, agents


def _fact_client():
    return _FakeClient(
        '{"is_correction": true, "entity": "Monaco Grand Prix", "attribute": "round", '
        '"value": "6", "kind": "fact", "intent": "permanent", "scope": {"season": 2026}}'
    )


def test_chat_write_preference():
    print("test_chat_write_preference")
    reply, agents = _chat("以后我说红牛，指的是 Red Bull Racing")
    check("回复确认已记住", "已记住" in reply and "Red Bull Racing" in reply, reply)
    check("纠正不进入常规 Agent 流程", agents == {"scope_guard"}, str(agents))

    records = store.list_memories(ALICE)
    check("空库写入一条", len(records) == 1, str(records))
    record = store.get_memory(records[0]["id"], ALICE)
    check("记录本人归属", record["owner_id"] == ALICE)
    check("记录来源会话", record["source_session_id"] == "sess_chat")
    check("新会话可检索",
          [r["value"] for r in retrieval.retrieve(
              ALICE, "分析红牛的策略", mode="quick_question").records] == ["Red Bull Racing"])
    check("其他用户不可见",
          retrieval.retrieve(BOB, "分析红牛的策略", mode="quick_question").records == [])


def test_chat_temporary_and_unknown():
    print("test_chat_temporary_and_unknown")
    reply, _ = _chat("这次红牛指 Racing Bulls")
    check("临时指令说明不落库", "不会写进长期记忆" in reply, reply)
    check("临时指令确实没写", store.list_memories(ALICE) == [])

    reply, _ = _chat("红牛指 Racing Bulls")
    check("意图不明先澄清", "以后" in reply and "这一次" in reply, reply)
    check("意图不明不写入", store.list_memories(ALICE) == [])


def test_chat_fact_verification():
    print("test_chat_fact_verification")
    original = fact_verifier.verify

    async def verify_ok(entity, attribute, value, scope=None):
        evidence = {"tool": "lookup_race", "source": "Jolpica 赛历",
                    "called_at": "2026-12-18T10:00:00", "params": {"season": 2026},
                    "result": {"found": True, "season": 2026, "round": 6,
                               "race_name": "Monaco Grand Prix"}}
        check_spec = {"entity": {"path": "race_name", "equals": "Monaco Grand Prix"},
                      "attribute": {"path": "round"},
                      "value": {"path": "round", "equals": 6},
                      "scope": [{"key": "season", "path": "season", "equals": 2026}]}
        return fact_verifier.VerifiedFact(
            entity="Monaco Grand Prix", attribute="round", value=6, scope={"season": 2026},
            evidence=evidence, evidence_check=check_spec,
        ), ""

    async def verify_fail(entity, attribute, value, scope=None):
        return None, "核验未通过：工具返回 5，与说法 6 不符"

    original_client = correction_intake.get_client
    correction_intake.get_client = lambda: _fact_client()
    fact_verifier.verify = verify_fail
    try:
        reply, _ = _chat("2026 摩纳哥其实是第 6 站", session_id="sess_fact")
        check("核验失败不写入", "没能核实" in reply and store.list_memories(ALICE) == [], reply)

        fact_verifier.verify = verify_ok
        reply, _ = _chat("2026 摩纳哥其实是第 6 站", session_id="sess_fact")
        check("核验通过后写入事实", "已记住" in reply, reply)
        records = store.list_memories(ALICE)
        check("事实记录带证据", len(records) == 1
              and store.get_memory(records[0]["id"], ALICE)["evidence"]["tool"] == "lookup_race",
              str(records))
    finally:
        fact_verifier.verify = original
        correction_intake.get_client = original_client


def test_switch_off_and_unknown_owner():
    print("test_switch_off_and_unknown_owner")
    client = _FakeClient('{"is_correction": true, "entity": "红牛", "attribute": "指代", '
                         '"value": "X", "kind": "preference", "intent": "permanent"}')
    original = correction_intake.get_client
    correction_intake.get_client = lambda: client
    os.environ["F1_MEMORY_LONG_TERM"] = "off"
    try:
        _chat("红牛是不是指别的", session_id="s")
        check("开关关闭时不识别也不创建", store.list_memories(ALICE) == [])
        check("开关关闭时不调用模型", client.calls == 0)
    finally:
        os.environ["F1_MEMORY_LONG_TERM"] = "on"
        correction_intake.get_client = original

    _chat("以后我说红牛，指的是 Red Bull Racing", owner_id=None)
    check("归属不明不创建记忆", store.list_memories(ALICE) == [])


# ---- 4. 更新接口不再接受客户端证据 ----

def test_update_ignores_client_evidence():
    print("test_update_ignores_client_evidence")
    import backend.main as main
    from backend.memory import user_control

    fields = set(main.UpdateMemoryRequest.model_fields)
    check("更新请求不再接受证据字段", not ({"evidence", "evidence_check"} & fields), str(fields))

    original = fact_verifier.verify
    calls = {"n": 0}

    async def verify_fail(entity, attribute, value, scope=None):
        calls["n"] += 1
        return None, "核验未通过"

    fact_verifier.verify = verify_fail
    try:
        record = store.add_memory(
            ALICE, "Monaco Grand Prix", 6, kind=store.KIND_FACT, status=ACTIVE,
            source=store.SOURCE_USER_EXPLICIT, attribute="round", scope={"season": 2026},
            evidence={"tool": "lookup_race", "source": "Jolpica 赛历",
                      "called_at": "2026-12-18T10:00:00", "params": {},
                      "result": {"round": 6, "race_name": "Monaco Grand Prix", "season": 2026}},
        )
        result = asyncio.run(user_control.update(ALICE, record["id"], 8))
        check("事实更新走服务端核验", calls["n"] == 1, str(calls))
        check("核验失败拒绝并保留旧值",
              not result.ok and store.get_memory(record["id"], ALICE)["status"] == ACTIVE,
              result.reason)
    finally:
        fact_verifier.verify = original


# ---- 5. 拒绝保存、实体抽取与普通提问（M1-4h）----

def test_refusal_is_never_saved():
    print("test_refusal_is_never_saved")
    # 就算模型一口咬定这是纠正，也不该落库
    refusing_model = (
        '{"is_correction": true, "entity": "红牛", "attribute": "指代", '
        '"value": "Racing Bulls", "kind": "preference", "intent": "permanent"}'
    )
    for prompt in (
        "不要记住红牛指 Racing Bulls",
        "别记红牛指 Racing Bulls",
        "不用记住红牛指 Racing Bulls",
        "不需要记住红牛指 Racing Bulls",
        "不记红牛指 Racing Bulls",
        "红牛指 Racing Bulls，别保存",
        "红牛指 Racing Bulls，不用写入",
        "红牛指 Racing Bulls，取消保存",
        "把红牛指 Racing Bulls 这条删掉",
        "红牛指 Racing Bulls，忘掉这条",
        "红牛指 Racing Bulls，这条作废",
    ):
        client = _FakeClient(refusing_model)
        correction, used = run_detect(prompt, client)
        check(f"规则不识别：{prompt}", correction_intake.detect_by_rule(prompt) is None)
        check(f"不调用模型：{prompt}", used.calls == 0, str(used.calls))
        check(f"整体不识别为纠正：{prompt}", correction is None, str(correction))

    _, agents = _chat("不要记住红牛指 Racing Bulls")
    check("拒绝保存时不写入", store.list_memories(ALICE) == [])
    check("拒绝保存时回到正常问答", "race_context" in agents, str(agents))


def test_entity_is_stored_cleanly():
    print("test_entity_is_stored_cleanly")
    for prompt in (
        "以后我说的红牛指 Red Bull Racing",
        "以后我说红牛，指的是 Red Bull Racing",
        "我说的红牛指 Red Bull Racing",
        "2026 年以后红牛指 Red Bull Racing",
        "以后的红牛指 Red Bull Racing",
        "把红牛改成 Red Bull Racing",
    ):
        rule = correction_intake.detect_by_rule(prompt)
        check(f"实体存为「红牛」：{prompt}", rule is not None and rule.entity == "红牛", str(rule))

    emphasised = correction_intake.detect_by_rule("以后我说红牛，指的是 Red Bull Racing，特别记住")
    check("「特别记住」是强调不是拒绝",
          emphasised is not None and emphasised.entity == "红牛"
          and emphasised.intent == correction_intake.PERMANENT, str(emphasised))

    scoped = correction_intake.detect_by_rule("2026 年以后红牛指 Red Bull Racing")
    check("带年份时范围仍抽出来", scoped is not None and scoped.scope.get("season") == 2026, str(scoped))

    _chat("以后我说的红牛指 Red Bull Racing")
    records = store.list_memories(ALICE)
    check("落库一条且实体是「红牛」", len(records) == 1 and records[0]["entity"] == "红牛", str(records))
    check("新会话问「分析红牛的策略」可命中",
          [r["value"] for r in retrieval.retrieve(
              ALICE, "分析红牛的策略", mode="quick_question").records] == ["Red Bull Racing"])


def test_ordinary_questions_are_not_corrections():
    print("test_ordinary_questions_are_not_corrections")
    wrong_model = (
        '{"is_correction": true, "entity": "红牛", "attribute": "指代", '
        '"value": "X", "kind": "preference", "intent": "temporary"}'
    )
    for prompt in (
        "这次红牛打算几停",
        "这次红牛指的是哪支车队",
        "这次红牛打算进站",
        "红牛指定了谁",
        "2026 摩纳哥是第几站",
    ):
        client = _FakeClient(wrong_model)
        correction, used = run_detect(prompt, client)
        check(f"规则不识别：{prompt}", correction_intake.detect_by_rule(prompt) is None)
        check(f"不调用模型：{prompt}", used.calls == 0, str(used.calls))
        check(f"整体不识别为纠正：{prompt}", correction is None, str(correction))

    for prompt in ("这次红牛打算几停", "这次红牛指的是哪支车队"):
        _, agents = _chat(prompt)
        check(f"交给正常问答：{prompt}", "race_context" in agents, str(agents))
        check(f"不落库：{prompt}", store.list_memories(ALICE) == [])


TESTS = (
    test_rule_detection,
    test_model_fallback,
    test_chat_write_preference,
    test_chat_temporary_and_unknown,
    test_chat_fact_verification,
    test_switch_off_and_unknown_owner,
    test_update_ignores_client_evidence,
    test_refusal_is_never_saved,
    test_entity_is_stored_cleanly,
    test_ordinary_questions_are_not_corrections,
)


def run_isolated(fn) -> None:
    original_db = store.DB_PATH
    original_env = os.environ.get("F1_MEMORY_LONG_TERM")
    with tempfile.TemporaryDirectory() as tmp:
        store.DB_PATH = Path(tmp) / "test_intake.db"
        os.environ["F1_MEMORY_LONG_TERM"] = "on"
        try:
            fn()
        finally:
            store.DB_PATH = original_db
            if original_env is None:
                os.environ.pop("F1_MEMORY_LONG_TERM", None)
            else:
                os.environ["F1_MEMORY_LONG_TERM"] = original_env


def main() -> int:
    for fn in TESTS:
        run_isolated(fn)
    print()
    if FAILURES:
        print(f"{len(FAILURES)} 项失败：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
