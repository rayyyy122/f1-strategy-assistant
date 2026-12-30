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

from backend.agents.base import AgentOutput, BaseAgent
from backend.harness import orchestrator as orch
from backend.memory import correction_intake
from backend.memory import fact_verifier
from backend.memory import long_term_store as store
from backend.memory import override_filter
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


# ---- 6. 跨轮确认纠正内容（M1-4l）----

def _with_client(content):
    """把纠正抽取用的模型换成替身，返回（原函数，替身）。"""
    client = _FakeClient(content)
    original = correction_intake.get_client
    correction_intake.get_client = lambda: client
    return original, client


def test_cross_turn_confirmation():
    print("test_cross_turn_confirmation")
    owner = "client_cross_turn"
    original, client = _with_client('{"is_correction": false}')
    try:
        reply1, _ = _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_A")
        check("第 1 轮先反问", "以后" in reply1 and "这一次" in reply1, reply1)
        check("第 1 轮不落库", store.list_memories(owner) == [])
        check("候选按用户与会话暂存", correction_intake.peek_pending(owner, "sess_A") is not None)
        check("其他会话没有候选", correction_intake.peek_pending(owner, "sess_B") is None)
        check("其他用户没有候选", correction_intake.peek_pending("someone_else", "sess_A") is None)

        _, agents_other = _chat("以后都这样", owner_id=owner, session_id="sess_B")
        check("其他会话的「以后都这样」确认不了候选",
              store.list_memories(owner) == [] and "race_context" in agents_other, str(agents_other))
        check("候选仍在", correction_intake.peek_pending(owner, "sess_A") is not None)
        calls_before = client.calls

        reply2, _ = _chat("以后都这样", owner_id=owner, session_id="sess_A")
        records = store.list_memories(owner)
        check("确认后只写入一条",
              len(records) == 1 and records[0]["entity"] == "红牛"
              and records[0]["value"] == "Racing Bulls", str(records))
        check("沿用原属性并生效", records[0]["attribute"] == "指代" and records[0]["status"] == ACTIVE)
        check("记录来源会话", records[0]["source_session_id"] == "sess_A")
        check("原话带上用户的确认", records[0]["utterance"] == "红牛指 Racing Bulls（用户确认：以后都这样）",
              str(records[0]["utterance"]))
        check("回复确认已记住", "已记住" in reply2, reply2)
        check("确认这轮不调用模型", client.calls == calls_before, str(client.calls))
        check("候选已清除", correction_intake.peek_pending(owner, "sess_A") is None)

        _chat("以后都这样", owner_id=owner, session_id="sess_A")
        check("重复回答不新增记录", len(store.list_memories(owner)) == 1)
    finally:
        correction_intake.get_client = original


def test_cross_turn_scope_temporary_cancel_and_ambiguous():
    print("test_cross_turn_scope_temporary_cancel_and_ambiguous")
    owner = "client_cross_turn_2"
    original, _ = _with_client('{"is_correction": false}')
    try:
        _chat("2026 年红牛指 Racing Bulls", owner_id=owner, session_id="sess_S")
        _chat("以后都这样", owner_id=owner, session_id="sess_S")
        records = store.list_memories(owner)
        check("确认后沿用原范围", len(records) == 1 and records[0]["scope"] == {"season": 2026}, str(records))

        _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_T")
        reply, _ = _chat("仅这次", owner_id=owner, session_id="sess_T")
        check("「仅这次」不写长期记忆", len(store.list_memories(owner)) == 1, str(store.list_memories(owner)))
        check("「仅这次」有明确回复", "不会写进长期记忆" in reply, reply)
        check("「仅这次」后候选已清除", correction_intake.peek_pending(owner, "sess_T") is None)

        _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_C")
        reply, _ = _chat("取消", owner_id=owner, session_id="sess_C")
        check("「取消」不写长期记忆", len(store.list_memories(owner)) == 1)
        check("「取消」有明确回复", "不记" in reply, reply)
        check("「取消」后候选已清除", correction_intake.peek_pending(owner, "sess_C") is None)

        _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_X")
        reply, _ = _chat("以后都这样，但这次先这样", owner_id=owner, session_id="sess_X")
        check("说不清时再问一次", "以后" in reply and "这一次" in reply, reply)
        check("说不清时不落库", len(store.list_memories(owner)) == 1)
        check("说不清时候选仍在", correction_intake.peek_pending(owner, "sess_X") is not None)

        _chat("轮胎指中性胎", owner_id=owner, session_id="sess_N")
        _, agents = _chat("分析 2026 摩纳哥", owner_id=owner, session_id="sess_N")
        check("新消息照常进问答", "race_context" in agents, str(agents))
        # M1-4n：切换话题会清掉旧候选，之后的「以后都这样」不能再确认它
        check("切换话题后候选清除", correction_intake.peek_pending(owner, "sess_N") is None)
        _chat("以后都这样", owner_id=owner, session_id="sess_N")
        check("之后单独回复「以后都这样」不写入旧候选",
              len(store.list_memories(owner)) == 1, str(store.list_memories(owner)))

        _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_R")
        _chat("以后红牛指 Racing Bulls", owner_id=owner, session_id="sess_R")
        check("重新说一遍按新纠正处理并覆盖候选",
              correction_intake.peek_pending(owner, "sess_R") is None
              and len(store.list_memories(owner)) == 1, str(store.list_memories(owner)))
    finally:
        correction_intake.get_client = original


def test_cross_turn_fact_confirmation():
    print("test_cross_turn_fact_confirmation")
    owner = "client_cross_turn_3"
    original_client, _ = _with_client(
        '{"is_correction": true, "entity": "Monaco Grand Prix", "attribute": "round", '
        '"value": "6", "kind": "fact", "intent": "unknown", "scope": {"season": 2026}}'
    )
    original_verify = fact_verifier.verify
    calls = {"n": 0}

    async def verify_ok(entity, attribute, value, scope=None):
        calls["n"] += 1
        evidence = {
            "tool": "lookup_race", "source": "Jolpica 赛历", "called_at": "2026-12-18T10:00:00",
            "params": {"season": 2026},
            "result": {"found": True, "season": 2026, "round": 6, "race_name": "Monaco Grand Prix"},
        }
        check_spec = {
            "entity": {"path": "race_name", "equals": "Monaco Grand Prix"},
            "attribute": {"path": "round"},
            "value": {"path": "round", "equals": 6},
            "scope": [{"key": "season", "path": "season", "equals": 2026}],
        }
        return fact_verifier.VerifiedFact(
            entity="Monaco Grand Prix", attribute="round", value=6, scope={"season": 2026},
            evidence=evidence, evidence_check=check_spec,
        ), ""

    fact_verifier.verify = verify_ok
    try:
        reply1, _ = _chat("2026 摩纳哥其实是第 6 站", owner_id=owner, session_id="sess_F")
        check("事实意图不明也先反问", "以后" in reply1 and store.list_memories(owner) == [], reply1)
        _chat("以后都这样", owner_id=owner, session_id="sess_F")
        records = store.list_memories(owner)
        check("确认后经服务端核验写入",
              len(records) == 1 and records[0]["kind"] == store.KIND_FACT
              and records[0]["evidence"]["tool"] == "lookup_race", str(records))
        check("只核验一次", calls["n"] == 1, str(calls["n"]))
    finally:
        correction_intake.get_client = original_client
        fact_verifier.verify = original_verify


def test_pending_candidate_expires():
    print("test_pending_candidate_expires")
    owner = "client_cross_turn_4"
    correction = correction_intake.Correction(entity="红牛", attribute="指代", value="Racing Bulls")
    check("暂存成功", correction_intake.remember_pending(owner, "sess_E", correction, "红牛指 Racing Bulls"))
    check("可取回", correction_intake.peek_pending(owner, "sess_E") is not None)

    original_time = correction_intake.time

    class _Later:
        @staticmethod
        def monotonic():
            return original_time.monotonic() + correction_intake.PENDING_TTL_SECONDS + 1

    correction_intake.time = _Later
    try:
        check("过期后取不到", correction_intake.peek_pending(owner, "sess_E") is None)
    finally:
        correction_intake.time = original_time
    check("没有会话就不暂存", correction_intake.remember_pending(owner, None, correction, "x") is False)


# ---- 7. 否定表达与跨轮误确认（M1-4n）----

def test_negated_single_turn_is_never_saved():
    print("test_negated_single_turn_is_never_saved")
    # 就算模型一口咬定这是纠正，也不该落库
    refusing_model = (
        '{"is_correction": true, "entity": "红牛", "attribute": "指代", '
        '"value": "Racing Bulls", "kind": "preference", "intent": "permanent"}'
    )
    for prompt in (
        "不要永久记住红牛指 Racing Bulls",
        "以后我说红牛指 Racing Bulls，但不要长期保存",
        "别长期记住红牛指 Racing Bulls",
        "我不想永久保存红牛指 Racing Bulls",
        "红牛指 Racing Bulls，以后不要这样理解",
        "以后我说红牛指 Racing Bulls，不要长期保存",
    ):
        client = _FakeClient(refusing_model)
        correction, used = run_detect(prompt, client)
        check(f"规则不识别：{prompt}", correction_intake.detect_by_rule(prompt) is None)
        check(f"不调用模型：{prompt}", used.calls == 0, str(used.calls))
        check(f"整体不识别为纠正：{prompt}", correction is None, str(correction))

    for prompt in ("不要永久记住红牛指 Racing Bulls", "以后我说红牛指 Racing Bulls，但不要长期保存"):
        _, agents = _chat(prompt, owner_id="client_neg", session_id="sess_neg")
        check(f"回到正常问答：{prompt}", "race_context" in agents, str(agents))
    check("否定表达不写入", store.list_memories("client_neg") == [],
          str(store.list_memories("client_neg")))

    rule = correction_intake.detect_by_rule("以后我说红牛，指的是 Red Bull Racing，特别记住")
    check("肯定表达仍识别", rule is not None and rule.intent == correction_intake.PERMANENT, str(rule))


def test_negated_replies_cancel_pending():
    print("test_negated_replies_cancel_pending")
    owner = "client_neg_reply"
    original, _ = _with_client('{"is_correction": false}')
    try:
        for i, reply in enumerate(("不要长期保存", "以后不要这样", "别长期记住这个", "不想永久保存")):
            session = f"sess_neg_{i}"
            asked, _ = _chat("红牛指 Racing Bulls", owner_id=owner, session_id=session)
            check(f"先反问：{reply}", "以后" in asked and "这一次" in asked, asked)
            _chat(reply, owner_id=owner, session_id=session)
            check(f"否定回答不写入：{reply}", store.list_memories(owner) == [],
                  str(store.list_memories(owner)))
            check(f"否定回答后候选清除：{reply}",
                  correction_intake.peek_pending(owner, session) is None)

        asked, _ = _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_switch")
        check("切换话题前先反问", "以后" in asked and "这一次" in asked, asked)
        _, agents = _chat("以后比赛会更精彩", owner_id=owner, session_id="sess_switch")
        check("切换话题时正常回答", "race_context" in agents, str(agents))
        check("切换话题时不写入", store.list_memories(owner) == [])
        check("切换话题后候选清除",
              correction_intake.peek_pending(owner, "sess_switch") is None)
        _chat("以后都这样", owner_id=owner, session_id="sess_switch")
        check("之后单独回复「以后都这样」不写入旧候选", store.list_memories(owner) == [],
              str(store.list_memories(owner)))
    finally:
        correction_intake.get_client = original


def test_explicit_and_temporary_replies_still_work():
    print("test_explicit_and_temporary_replies_still_work")
    owner = "client_reply_ok"
    original, _ = _with_client('{"is_correction": false}')
    try:
        _chat("红牛指 Racing Bulls", owner_id=owner, session_id="sess_ok_0")
        reply, _ = _chat("以后都这样", owner_id=owner, session_id="sess_ok_0")
        check("「以后都这样」保存一次",
              "已记住" in reply and len(store.list_memories(owner)) == 1, reply)
        _chat("轮胎指 Alpha", owner_id=owner, session_id="sess_ok_1")
        _chat("长期", owner_id=owner, session_id="sess_ok_1")
        _chat("梅赛德斯指 Beta", owner_id=owner, session_id="sess_ok_2")
        _chat("一直这样", owner_id=owner, session_id="sess_ok_2")
        values = sorted(r["value"] for r in store.list_memories(owner) if r["status"] == ACTIVE)
        check("明确确认都能保存", values == ["Alpha", "Beta", "Racing Bulls"], str(values))

        _chat("法拉利指 Gamma", owner_id=owner, session_id="sess_ok_3")
        reply, _ = _chat("仅这次", owner_id=owner, session_id="sess_ok_3")
        check("「仅这次」不落库",
              "不会写进长期记忆" in reply
              and "Gamma" not in [r["value"] for r in store.list_memories(owner)], reply)

        _chat("迈凯伦指 Delta", owner_id=owner, session_id="sess_ok_4")
        reply, _ = _chat("以后都这样，但这次先这样", owner_id=owner, session_id="sess_ok_4")
        check("说不清时再问一次", "以后" in reply and "这一次" in reply, reply)
        check("说不清时不落库", "Delta" not in [r["value"] for r in store.list_memories(owner)])
    finally:
        correction_intake.get_client = original


# ---- 9. 本轮明确指定的临时指代（M1-5b）----

def test_turn_directives():
    print("test_turn_directives")

    def pairs(prompt):
        return [(i["entity"], i["value"]) for i in correction_intake.temporary_assignments(prompt)]

    for prompt in (
        "这次红牛指 Racing Bulls。红牛是哪支车队？",
        "这次红牛指 Racing Bulls，红牛是哪支车队？",
        "红牛是哪支车队？这次红牛指 Racing Bulls",
        "这次红牛指 Racing Bulls，分析一下他们的策略",
        "这次红牛代表 Racing Bulls",
        "2026 年这次红牛指 Racing Bulls",
    ):
        check(f"抽出本轮指代：{prompt}", pairs(prompt) == [("红牛", "Racing Bulls")], str(pairs(prompt)))

    for prompt in (
        "以后我说红牛，指的是 Red Bull Racing",        # 永久纠正：走写入，不给本轮指令
        "红牛指 Racing Bulls",                          # 意图不明
        "这次红牛指的是哪支车队",                        # 提问
        "这次红牛打算几停",                              # 普通提问
        "这次红牛指 Racing Bulls 还是 Red Bull Racing",  # 选择问
        "这次红牛指的不是 Racing Bulls",                  # 否定
        "这次红牛的指代是 Racing Bulls",                  # 结构不明确
        "这次把摩纳哥轮次改成 8",                         # 比赛事实，不因一句话改写
        "这次红牛指 Racing Bulls 吗？",                   # 追问
        "不要永久记住红牛指 Racing Bulls",                # 拒绝保存
        "这次红牛指 Racing Bulls，以后都这样",             # 永久与临时混在一起
        "这次红牛指 Red Bull Racing 的二队",              # 值带修饰语
    ):
        check(f"不给本轮指令：{prompt}", pairs(prompt) == [], str(pairs(prompt)))

    text = correction_intake.render_turn_directive("这次红牛指 Racing Bulls。红牛是哪支车队？")
    check("指令写明仅本次有效", "仅本次有效" in text and "「红牛」指 Racing Bulls" in text, text)
    check("没有指代时返回空串", correction_intake.render_turn_directive("什么是 DRS？") == "")
    check("重复的只留一次",
          pairs("这次红牛指 Racing Bulls。这次红牛指 Racing Bulls") == [("红牛", "Racing Bulls")])


def test_turn_directives_reach_agents():
    print("test_turn_directives_reach_agents")
    owner = "client_turn_directive"
    contexts: list[dict] = []

    class _Capture:
        async def run(self, context, event_queue=None, force_first_tool_call=None):
            contexts.append(context)
            return AgentOutput(agent_name="race_context", data={}, raw_text="ok", tool_evidence=[])

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="quick_question")

    def run_once(prompt):
        contexts.clear()
        original = (orch.route_intent, orch.AGENT_FACTORIES)
        orch.route_intent = fake_route
        orch.AGENT_FACTORIES = {"race_context": lambda: _Capture()}
        try:
            async def run():
                async for _ in orch.handle_prompt(prompt, [], MemoryManager(),
                                                  owner_id=owner, session_id="sess_turn"):
                    pass

            asyncio.run(run())
        finally:
            orch.route_intent, orch.AGENT_FACTORIES = original
        return contexts[0] if contexts else {}

    _chat("以后我说红牛，指的是 Red Bull Racing", owner_id=owner, session_id="sess_save")
    saved = [r["value"] for r in store.list_memories(owner)]
    check("先存一条长期指代", saved == ["Red Bull Racing"], str(saved))

    ctx = run_once("这次红牛指 Racing Bulls。红牛是哪支车队？")
    directives = ctx.get("turn_directives", "")
    check("本轮指代作为独立字段传给 Agent", "Racing Bulls" in directives, str(ctx))
    check("冲突的长期值不注入", "Red Bull Racing" not in ctx.get("memory_block", ""), str(ctx))
    check("本轮指代不落库", [r["value"] for r in store.list_memories(owner)] == ["Red Bull Racing"])

    message = BaseAgent._build_user_message(None, {"task": "任务", "prompt": "问题",
                                                  "turn_directives": directives})
    check("Agent 消息里出现本轮指代", "Racing Bulls" in message, message)
    check("没有指代时不出现该段落",
          "本轮用户明确指定" not in BaseAgent._build_user_message(None, {"task": "任务", "prompt": "问题"}))

    # 普通提问：覆盖判断换成替身（不排除任何记录），免得测试真的去调模型
    original_decide = override_filter.decide_excluded

    async def keep_all(prompt, records):
        return set()

    override_filter.decide_excluded = keep_all
    try:
        ctx = run_once("红牛是哪支车队？")
    finally:
        override_filter.decide_excluded = original_decide
    check("普通提问不带指代指令", ctx.get("turn_directives", "") == "", str(ctx))
    check("普通提问照常注入长期记忆", "Red Bull Racing" in ctx.get("memory_block", ""), str(ctx))

    original_env = os.environ.get("F1_MEMORY_LONG_TERM")
    os.environ["F1_MEMORY_LONG_TERM"] = "off"
    try:
        ctx = run_once("这次红牛指 Racing Bulls。红牛是哪支车队？")
    finally:
        if original_env is None:
            os.environ.pop("F1_MEMORY_LONG_TERM", None)
        else:
            os.environ["F1_MEMORY_LONG_TERM"] = original_env
    check("开关关闭时同样给出本轮指代", "Racing Bulls" in ctx.get("turn_directives", ""), str(ctx))
    check("开关关闭时不注入长期记忆", ctx.get("memory_block", "") == "", str(ctx))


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
    test_cross_turn_confirmation,
    test_cross_turn_scope_temporary_cancel_and_ambiguous,
    test_cross_turn_fact_confirmation,
    test_pending_candidate_expires,
    test_negated_single_turn_is_never_saved,
    test_negated_replies_cancel_pending,
    test_explicit_and_temporary_replies_still_work,
    test_turn_directives,
    test_turn_directives_reach_agents,
)


def run_isolated(fn) -> None:
    original_db = store.DB_PATH
    original_env = os.environ.get("F1_MEMORY_LONG_TERM")
    correction_intake._pending.clear()  # 待确认候选是进程内状态，用例之间不带过去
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
