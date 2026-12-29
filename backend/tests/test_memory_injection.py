"""M1-3 回归测试：长期记忆的检索与注入（含 M1-3a / M1-3b / M1-3c / M1-3e）。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_memory_injection.py
"""

import asyncio
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

from backend.agents.base import AgentOutput, BaseAgent
from backend.harness import orchestrator as orch
from backend.harness.logger import token_tracker
from backend.memory import long_term_store as store
from backend.memory import override_filter
from backend.memory import retrieval
from backend.memory import write_guard as guard
from backend.memory.manager import MemoryManager
from backend.models.schemas import Intent

FAILURES: list[str] = []

ALICE = "client_alice"
BOB = "client_bob"
USER = store.SOURCE_USER_EXPLICIT
ACTIVE = store.STATUS_ACTIVE


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def write_pref(owner, entity, value, attribute="指代", **kwargs):
    kwargs.setdefault("source_session_id", "sess_abc")
    return guard.submit_correction(
        owner, entity, attribute, value, f"我说的{entity}是{value}", source=USER, **kwargs,
    )


def race_evidence(round_value=6, called_at="2026-12-18T10:00:00"):
    return {
        "tool": "lookup_race", "source": "Jolpica 赛历", "called_at": called_at,
        "params": {"season": 2026},
        "result": {"found": True, "season": 2026, "round": round_value,
                   "race_name": "Monaco Grand Prix"},
    }


def race_check(round_value=6):
    return {
        "entity": {"path": "race_name", "equals": "Monaco Grand Prix"},
        "attribute": {"path": "round"},
        "value": {"path": "round", "equals": round_value},
        "scope": [{"key": "season", "path": "season", "equals": 2026}],
    }


class _CaptureAgent:
    """记录收到的 context，不真正调用模型。"""

    def __init__(self, sink: dict, name: str = "race_context"):
        self.sink = sink
        self.name = name

    async def run(self, context, event_queue=None, force_first_tool_call=None):
        self.sink.setdefault("contexts", []).append(context)
        return AgentOutput(agent_name=self.name, data={}, raw_text="ok", tool_evidence=[])


class _FakeClient:
    """给临时指代判断用的假模型客户端。"""

    def __init__(self, content: str | None = None, error: Exception | None = None):
        self.content = content
        self.error = error
        self.calls = 0
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        message = types.SimpleNamespace(content=self.content)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=message)],
            usage=types.SimpleNamespace(prompt_tokens=321, completion_tokens=12),
        )


# ---- 1. 开关关闭：不读也不写 ----

def test_switch_off_touches_nothing():
    print("test_switch_off_touches_nothing")
    os.environ["F1_MEMORY_LONG_TERM"] = "off"
    called = {"read": False}
    original = store.list_injectable

    def boom(*args, **kwargs):
        called["read"] = True
        raise AssertionError("开关关闭时不应读取长期记忆")

    store.list_injectable = boom
    try:
        result = retrieval.retrieve(ALICE, "分析红牛", mode="quick_question")
        check("检索返回空", result.records == [] and result.notes == [])
        d = write_pref(ALICE, "红牛", "Red Bull Racing")
        check("写入被拒绝", d.rejected and "开关已关闭" in d.reason, d.reason)
        check("没有读取存储", called["read"] is False)
    finally:
        store.list_injectable = original


# ---- 2. 模式与历史匹配（M1-3b）----

def test_mode_and_history_matching():
    print("test_mode_and_history_matching")
    d = write_pref(ALICE, "红牛", "Red Bull Racing")
    check("写入成功", d.accepted and d.status == ACTIVE, d.reason)

    hit = retrieval.retrieve(ALICE, "分析红牛的轮胎策略", mode="quick_question")
    check("当前提到实体时命中", [r["value"] for r in hit.records] == ["Red Bull Racing"], str(hit.records))
    block = retrieval.render_memory_block(hit)
    check("注入块带来源会话", "sess_abc" in block, block)
    check("注入块带日期", d.record["created_at"][:10] in block, block)
    check("注入块声明当前说法优先", "当前对话中的明确说法优先" in block, block)

    check("用户 B 不受影响",
          retrieval.retrieve(BOB, "分析红牛的轮胎策略", mode="quick_question").records == [])
    check("无关问题不注入",
          retrieval.retrieve(ALICE, "什么是 DRS", mode="quick_question").records == [])

    history = [{"role": "user", "content": "分析红牛的轮胎策略"}]
    check("独立快问不因历史提及而注入",
          retrieval.retrieve(ALICE, "什么是 DRS", mode="quick_question", history=history).records == [])
    check("追问仍按历史里的实体检索",
          len(retrieval.retrieve(ALICE, "为什么选硬胎", mode="follow_up", history=history).records) == 1)

    called = {"read": False}
    original = store.list_injectable

    def spy(*args, **kwargs):
        called["read"] = True
        return []

    store.list_injectable = spy
    try:
        for mode in ("greeting", "off_topic"):
            check(f"{mode} 跳过检索",
                  retrieval.retrieve(ALICE, "你好", mode=mode).records == [])
        check("跳过时没有读存储", called["read"] is False)
    finally:
        store.list_injectable = original


# ---- 3. 赛季/轮次、冲突与有效期（M1-3a）----

def test_scope_conflict_and_validity():
    print("test_scope_conflict_and_validity")
    write_pref(ALICE, "红牛", "Racing Bulls", scope={"season": 2025})
    write_pref(ALICE, "红牛", "Red Bull Racing", scope={"season": 2026})

    unknown = retrieval.retrieve(ALICE, "红牛是谁", mode="quick_question")
    check("赛季不明且值矛盾时不注入", unknown.records == [], str(unknown.records))
    check("给出追问提示", len(unknown.notes) == 1 and "请先确认赛季" in unknown.notes[0],
          str(unknown.notes))
    block = retrieval.render_memory_block(unknown)
    check("提示写进注入块", "请先确认赛季" in block, block)
    check("提示列出涉及的范围", "2025" in block and "2026" in block, block)
    check("提示点名实体与属性", "「红牛」的指代" in block, block)
    check("提示不出现任一冲突值",
          "Racing Bulls" not in block and "Red Bull Racing" not in block, block)

    y2026 = retrieval.retrieve(ALICE, "红牛是谁", mode="quick_question", season=2026)
    check("明确赛季后只注入该赛季的值",
          [r["value"] for r in y2026.records] == ["Red Bull Racing"], str(y2026.records))
    check("明确赛季后没有追问提示", y2026.notes == [])
    check("注入块展示适用范围", "适用范围 2026" in retrieval.render_memory_block(y2026))

    y2025 = retrieval.retrieve(ALICE, "红牛是谁", mode="quick_question", season=2025)
    check("另一赛季注入另一条", [r["value"] for r in y2025.records] == ["Racing Bulls"])

    write_pref(ALICE, "进站", "第20圈", attribute="窗口", scope={"season": 2026, "round": 6})
    check("轮次不匹配不注入",
          retrieval.retrieve(ALICE, "进站", mode="quick_question", season=2026, round_num=9).records == [])
    check("轮次匹配注入",
          len(retrieval.retrieve(ALICE, "进站", mode="quick_question",
                                 season=2026, round_num=6).records) == 1)

    store.add_memory(
        ALICE, "轮胎", "硬胎", kind=store.KIND_PREFERENCE, status=ACTIVE, source=USER,
        attribute="默认", expires_at=(datetime.now() - timedelta(days=1)).isoformat(),
    )
    check("过期记录不注入",
          retrieval.retrieve(ALICE, "轮胎", mode="quick_question").records == [])


# ---- 4. 待核、已替代、已撤销都不注入 ----

def test_status_filters():
    print("test_status_filters")
    write_pref(ALICE, "红牛", "Red Bull Racing")
    write_pref(ALICE, "红牛", "Racing Bulls", update_intent=guard.UPDATE_INTENT_UNKNOWN)
    check("冲突待核期间不注入",
          retrieval.retrieve(ALICE, "红牛", mode="quick_question").records == [])

    confirmed = write_pref(ALICE, "红牛", "Racing Bulls",
                           update_intent=guard.UPDATE_INTENT_PERMANENT)
    check("确认后只注入选中值",
          [r["value"] for r in retrieval.retrieve(ALICE, "红牛", mode="quick_question").records]
          == ["Racing Bulls"])

    store.update_memory(confirmed.record["id"], ALICE, status=store.STATUS_REVOKED)
    check("撤销后不注入",
          retrieval.retrieve(ALICE, "红牛", mode="quick_question").records == [])


# ---- 5. 条数与 token 预算 ----

def test_budget_and_limit():
    print("test_budget_and_limit")
    for i in range(5):
        write_pref(ALICE, f"车队{i}", f"值{i}")
    text = " ".join(f"车队{i}" for i in range(5))

    check("默认全部注入",
          len(retrieval.retrieve(ALICE, text, mode="quick_question").records) == 5)

    os.environ["F1_MEMORY_MAX_RECORDS"] = "2"
    check("条数上限生效",
          len(retrieval.retrieve(ALICE, text, mode="quick_question").records) == 2)
    os.environ.pop("F1_MEMORY_MAX_RECORDS")

    os.environ["F1_MEMORY_MAX_TOKENS"] = "5"
    check("预算过小时一条都不注入",
          retrieval.retrieve(ALICE, text, mode="quick_question").records == [])
    os.environ["F1_MEMORY_MAX_TOKENS"] = "120"
    limited = retrieval.retrieve(ALICE, text, mode="quick_question")
    check("预算内只注入部分", 0 < len(limited.records) < 5, str(len(limited.records)))
    check("注入块不超过预算",
          retrieval.estimate_tokens(retrieval.render_memory_block(limited)) <= 120)


# ---- 6. 检索失败与归属不明 ----

def test_failure_and_unknown_owner():
    print("test_failure_and_unknown_owner")
    original = store.list_injectable

    def boom(*args, **kwargs):
        raise RuntimeError("数据库坏了")

    store.list_injectable = boom
    try:
        result = retrieval.retrieve(ALICE, "红牛", mode="quick_question")
        check("检索失败返回空且不抛", result.records == [] and result.notes == [])
    finally:
        store.list_injectable = original

    called = {"read": False}

    def spy(*args, **kwargs):
        called["read"] = True
        return []

    store.list_injectable = spy
    try:
        for owner in (None, "", "   "):
            check(f"归属 {owner!r} 返回空",
                  retrieval.retrieve(owner, "红牛", mode="quick_question").records == [])
        check("归属不明时不读存储", called["read"] is False)
    finally:
        store.list_injectable = original


# ---- 7. 事实注入与核验证据展示（M1-3e）----

def test_fact_injection_and_evidence():
    print("test_fact_injection_and_evidence")
    d = guard.submit_correction(
        ALICE, "Monaco Grand Prix", "轮次", 6, "2026 摩纳哥是第 6 站",
        source=USER, kind=store.KIND_FACT, scope={"season": 2026},
        evidence=race_evidence(6), evidence_check=race_check(6), source_session_id="sess_fact",
    )
    check("事实写入成功", d.accepted, d.reason)
    result = retrieval.retrieve(ALICE, "分析 Monaco Grand Prix 的策略",
                                mode="quick_question", season=2026)
    check("事实可注入且属性是规范键",
          len(result.records) == 1 and result.records[0]["attribute"] == "round", str(result.records))
    block = retrieval.render_memory_block(result)
    check("展示证据工具名", "lookup_race" in block, block)
    check("展示数据来源", "Jolpica 赛历" in block, block)
    check("展示核验时间", "核验 2026-12-18T10:00:00" in block, block)
    check("展示适用场次", "适用范围 2026" in block, block)

    store.add_memory(
        ALICE, "Silverstone Circuit", 9, kind=store.KIND_FACT, status=ACTIVE, source=USER,
        attribute="round", scope={"season": 2026},
        evidence={"tool": "lookup_race", "result": {"round": 9}}, source_session_id="sess_x",
    )
    partial = retrieval.retrieve(ALICE, "Silverstone Circuit", mode="quick_question", season=2026)
    partial_block = retrieval.render_memory_block(partial)
    check("缺失字段标为未知", "证据 lookup_race（未知），核验 未知" in partial_block, partial_block)
    check("不用写入时间代替核验时间",
          partial_block.count("核验 未知") == 1, partial_block)


# ---- 8. Agent 消息构建 ----

def test_base_renders_block():
    print("test_base_renders_block")
    block = retrieval.render_memory_block([{
        "kind": store.KIND_PREFERENCE, "entity": "红牛", "attribute": "指代",
        "value": "Red Bull Racing", "source_session_id": "sess_abc",
        "created_at": "2026-12-20T10:00:00",
    }])
    # _build_user_message 只用 context，不碰 self；这样不必构造 Agent（会创建模型客户端）
    with_block = BaseAgent._build_user_message(
        None, {"task": "任务", "prompt": "问题", "memory_block": block}
    )
    check("消息里出现注入块", block in with_block)
    without = BaseAgent._build_user_message(None, {"task": "任务", "prompt": "问题"})
    check("没有记忆时不出现注入块", "用户长期记忆" not in without)
    check("空块不注入", "用户长期记忆" not in BaseAgent._build_user_message(
        None, {"task": "任务", "prompt": "问题", "memory_block": ""}))


# ---- 9. 当前明确指令优先（M1-3c）----

def test_override_filter():
    print("test_override_filter")
    preference = {"id": "mem_1", "kind": store.KIND_PREFERENCE, "entity": "红牛",
                  "attribute": "指代", "value": "Red Bull Racing"}
    fact = {"id": "mem_2", "kind": store.KIND_FACT, "entity": "Monaco Grand Prix",
            "attribute": "round", "value": "6"}
    records = [preference, fact]
    original = override_filter.get_client

    def run_with(content=None, error=None, prompt="红牛指的是谁？", recs=records):
        client = _FakeClient(content, error)
        override_filter.get_client = lambda: client
        try:
            return asyncio.run(override_filter.filter_overridden(prompt, recs)), client
        finally:
            override_filter.get_client = original

    kept, _ = run_with('{"exclude": [1]}')
    check("冲突偏好被排除", [r["id"] for r in kept] == ["mem_2"], str(kept))
    check("事实不受影响", any(r["id"] == "mem_2" for r in kept))

    kept, _ = run_with('{"exclude": []}')
    check("模型说无冲突时原样返回", [r["id"] for r in kept] == ["mem_1", "mem_2"])

    kept, _ = run_with('```json\n{"exclude": [1]}\n```')
    check("能解析代码块包裹的 JSON", [r["id"] for r in kept] == ["mem_2"])

    kept, _ = run_with("这不是 JSON")
    check("解析失败时原样返回", [r["id"] for r in kept] == ["mem_1", "mem_2"])

    kept, _ = run_with('{"exclude": [9]}')
    check("越界编号被忽略", [r["id"] for r in kept] == ["mem_1", "mem_2"])

    kept, _ = run_with(error=RuntimeError("模型不可用"))
    check("判断失败时原样返回", [r["id"] for r in kept] == ["mem_1", "mem_2"])

    _, client = run_with('{"exclude": [1]}', recs=[fact])
    check("没有偏好时不调用模型", client.calls == 0)

    kept, client = run_with('{"exclude": [1]}', prompt="   ")
    check("当前没有说话时不调用模型", client.calls == 0 and len(kept) == 2)

    # ---- 规则优先：明确临时指代不需要模型 ----
    kept, client = run_with('{"exclude": [1]}', prompt="这次红牛指 Racing Bulls")
    check("规则直接排除冲突偏好", [r["id"] for r in kept] == ["mem_2"], str(kept))
    check("规则命中时不调用模型", client.calls == 0)

    kept, _ = run_with(error=RuntimeError("超时"), prompt="这次红牛指 Racing Bulls")
    check("模型不可用时规则排除仍生效", [r["id"] for r in kept] == ["mem_2"], str(kept))

    # ---- token 用量纳入统计 ----
    before = (token_tracker.total_input, token_tracker.total_output)
    run_with('{"exclude": []}')
    after = (token_tracker.total_input, token_tracker.total_output)
    check("模型调用的 token 计入统计", after[0] > before[0] and after[1] > before[1],
          f"{before} -> {after}")


# ---- 10. 编排器接线 ----

def test_orchestrator_wiring():
    print("test_orchestrator_wiring")
    write_pref(ALICE, "红牛", "Red Bull Racing")

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="quick_question")

    async def identity_decide(prompt, records):
        return set()

    async def exclude_first_decide(prompt, records):
        return {records[0]["id"]} if records else set()

    def run_once(sink: dict, owner_id, prompt="分析红牛的轮胎策略"):
        original = (orch.route_intent, orch.AGENT_FACTORIES)
        orch.route_intent = fake_route
        orch.AGENT_FACTORIES = {"race_context": lambda: _CaptureAgent(sink)}
        try:
            async def run():
                async for _ in orch.handle_prompt(prompt, [], MemoryManager(), owner_id=owner_id):
                    pass
            asyncio.run(run())
        finally:
            orch.route_intent, orch.AGENT_FACTORIES = original
        return (sink.get("contexts") or [{}])[0].get("memory_block", "")

    original_decide = override_filter.decide_excluded
    override_filter.decide_excluded = identity_decide
    try:
        check("编排器把记忆块传给 Agent", "Red Bull Racing" in run_once({}, ALICE))
        check("别的用户不注入", run_once({}, BOB) == "")

        override_filter.decide_excluded = exclude_first_decide
        block = run_once({}, ALICE, prompt="这次红牛指 Racing Bulls")
        check("本次临时指代覆盖长期偏好", "Red Bull Racing" not in block, block)
        check("长期记录未被改写",
              [r["value"] for r in store.list_injectable(ALICE)] == ["Red Bull Racing"])
    finally:
        override_filter.decide_excluded = original_decide

    original_read = store.list_injectable

    def boom(*args, **kwargs):
        raise RuntimeError("数据库坏了")

    store.list_injectable = boom
    try:
        check("检索失败时继续原有分析", run_once({}, ALICE) == "")
    finally:
        store.list_injectable = original_read


# ---- 11. 最终确认赛季/轮次后重新筛选（M1-3a）----

def test_refilter_after_final_confirmation():
    print("test_refilter_after_final_confirmation")
    calls: list[dict] = []

    async def spy_lookup(*, mode, extra_text="", season=None, round_num=None):
        calls.append({"mode": mode, "season": season, "round_num": round_num})
        return ""

    class _Intake:
        async def run(self, context, event_queue=None, force_first_tool_call=None):
            return AgentOutput(
                agent_name="intake",
                data={"extracted": {"season": 2026, "round": 6, "team": "Ferrari",
                                    "driver": "Charles Leclerc"}},
                raw_text="", tool_evidence=[],
            )

    original = (orch.AGENT_FACTORIES, orch._load_race_data, orch.save_trace,
                orch._compute_next_missing)
    orch.AGENT_FACTORIES = {
        "intake": lambda: _Intake(),
        "race_context": lambda: _CaptureAgent({}, "race_context"),
        "tire_strategist": lambda: _CaptureAgent({}, "tire_strategist"),
        "competitor_analyst": lambda: _CaptureAgent({}, "competitor_analyst"),
        "synthesis": lambda: _CaptureAgent({}, "synthesis"),
    }

    async def fake_load(season, round_num):
        return {}

    def fake_save(**kwargs):
        return "trace_x"

    async def fake_missing(extracted):
        return None

    orch._load_race_data, orch.save_trace, orch._compute_next_missing = fake_load, fake_save, fake_missing
    try:
        async def run():
            async for _ in orch._run_intake_then_pre_race(
                Intent(mode="pre_race", season=2026, round=5, team="Ferrari",
                       driver="Charles Leclerc"),
                "分析 2026 摩纳哥", [], asyncio.Queue(), MemoryManager(),
                memory_lookup=spy_lookup,
            ):
                pass
        asyncio.run(run())
    finally:
        orch.AGENT_FACTORIES, orch._load_race_data, orch.save_trace, orch._compute_next_missing = original

    check("intake 与赛前各取一次记忆", len(calls) == 2, str(calls))
    check("intake 用路由给的轮次", calls and calls[0]["round_num"] == 5, str(calls))
    check("赛前按最终确认的轮次重新筛选",
          len(calls) == 2 and calls[1]["round_num"] == 6 and calls[1]["mode"] == "pre_race",
          str(calls))


# ---- 12. 快问、赛道介绍与降级追问拿到已确认场次（M1-3f）----

def test_quick_gets_confirmed_race():
    print("test_quick_gets_confirmed_race")
    write_pref(ALICE, "红牛", "Racing Bulls", scope={"season": 2025})
    write_pref(ALICE, "红牛", "Red Bull Racing", scope={"season": 2026})

    def run_once(sink: dict, memory, route, prompt):
        original = (orch.route_intent, orch.AGENT_FACTORIES)
        orch.route_intent = route
        orch.AGENT_FACTORIES = {"race_context": lambda: _CaptureAgent(sink)}
        try:
            async def run():
                async for _ in orch.handle_prompt(prompt, [], memory, owner_id=ALICE):
                    pass
            asyncio.run(run())
        finally:
            orch.route_intent, orch.AGENT_FACTORIES = original
        return (sink.get("contexts") or [{}])[0].get("memory_block", "")

    async def route_with_season(prompt, history=None, **kwargs):
        return Intent(mode="quick_question", season=2026)

    block = run_once({}, MemoryManager(), route_with_season, "2026 年红牛指谁？")
    check("快问拿到 router 识别的赛季", "Red Bull Racing" in block, block)
    check("快问不再要求澄清赛季", "请先确认" not in block, block)
    check("快问不注入其他赛季的值", "Racing Bulls" not in block, block)

    # router 没给赛季时，用会话里已确认的比赛；轮次只在赛季一致时回退
    write_pref(ALICE, "轮胎", "中性胎", attribute="默认", scope={"season": 2026, "round": 5})
    write_pref(ALICE, "轮胎", "硬胎", attribute="默认", scope={"season": 2026, "round": 6})

    async def route_bare(prompt, history=None, **kwargs):
        return Intent(mode="quick_question")

    memory = MemoryManager()
    memory.working.intent = {"mode": "pre_race", "season": 2026, "round": 6,
                             "race_name": "Monaco Grand Prix"}
    block2 = run_once({}, memory, route_bare, "轮胎用哪种？")
    check("router 没给赛季时用已确认场次", "硬胎" in block2 and "中性胎" not in block2, block2)

    other_season = MemoryManager()
    other_season.working.intent = {"mode": "pre_race", "season": 2025, "round": 5}
    block3 = run_once({}, other_season, route_with_season, "2026 年红牛指谁？")
    check("赛季不一致时不混用已确认轮次", "Red Bull Racing" in block3, block3)


# ---- 13. 预算硬约束（M1-3h）----

def test_budget_hard_cap():
    print("test_budget_hard_cap")
    write_pref(ALICE, "红牛", "Racing Bulls", scope={"season": 2025})
    write_pref(ALICE, "红牛", "Red Bull Racing", scope={"season": 2026})
    write_pref(ALICE, "轮胎", "中性胎", attribute="默认", scope={"season": 2025})
    write_pref(ALICE, "轮胎", "硬胎", attribute="默认", scope={"season": 2026})
    write_pref(ALICE, "车队", "法拉利")

    def fits(result, budget):
        text = retrieval.render_memory_block(result)
        return text == "" or retrieval.estimate_tokens(text) <= budget

    os.environ["F1_MEMORY_MAX_TOKENS"] = "40"
    only_note = retrieval.retrieve(ALICE, "红牛是谁", mode="quick_question")
    check("仅有提示时也不超预算", fits(only_note, 40),
          str(retrieval.estimate_tokens(retrieval.render_memory_block(only_note))))

    multi = retrieval.retrieve(ALICE, "红牛和轮胎", mode="quick_question")
    check("多个冲突组也不超预算", fits(multi, 40),
          str(retrieval.estimate_tokens(retrieval.render_memory_block(multi))))

    mixed = retrieval.retrieve(ALICE, "红牛、轮胎和车队", mode="quick_question")
    check("提示与普通记录混合也不超预算", fits(mixed, 40),
          str(retrieval.estimate_tokens(retrieval.render_memory_block(mixed))))

    os.environ["F1_MEMORY_MAX_TOKENS"] = "3"
    tiny = retrieval.retrieve(ALICE, "车队", mode="quick_question")
    check("连标题都放不下时返回空", retrieval.render_memory_block(tiny) == "")


# ---- 14. 同一请求内复用相同输入的判定结果（M1-3i）----

def test_decision_cached_within_request():
    print("test_decision_cached_within_request")
    write_pref(ALICE, "红牛", "Red Bull Racing")
    client = _FakeClient('{"exclude": [1]}')
    original_client = override_filter.get_client
    override_filter.get_client = lambda: client
    try:
        lookup = orch._make_memory_lookup(ALICE, "红牛指的是谁？", [])

        async def run():
            await lookup(mode="quick_question")
            await lookup(mode="quick_question")

        asyncio.run(run())
    finally:
        override_filter.get_client = original_client
    check("相同输入的判定只调用一次模型", client.calls == 1, str(client.calls))


# ---- 15. 待清理会话的记忆不注入（M1-4i）----

def test_queued_cleanup_sessions_are_not_injected():
    print("test_queued_cleanup_sessions_are_not_injected")
    from backend.memory import user_control

    from_a = write_pref(ALICE, "红牛", "Red Bull Racing", scope={"season": 2025},
                       source_session_id="sess_A")
    from_b = write_pref(ALICE, "红牛", "Racing Bulls", scope={"season": 2026},
                       source_session_id="sess_B")
    write_pref(BOB, "红牛", "Red Bull Racing", scope={"season": 2025}, source_session_id="sess_A")
    write_pref(ALICE, "轮胎", "中性胎", attribute="默认", source_session_id=None)

    original_delete = store.delete_memories_by_session

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    store.delete_memories_by_session = boom
    try:
        cleanup = user_control.cleanup_session(ALICE, "sess_A")
        check("清理失败后入队", cleanup.outcome == "pending", cleanup.outcome)

        y2025 = retrieval.retrieve(ALICE, "红牛", mode="quick_question", season=2025)
        check("待清理会话的记录不注入", y2025.records == [] and y2025.notes == [], str(y2025))
        check("注入块为空", retrieval.render_memory_block(y2025) == "")

        any_season = retrieval.retrieve(ALICE, "红牛", mode="quick_question")
        check("其他会话的记录照常注入",
              [r["value"] for r in any_season.records] == ["Racing Bulls"], str(any_season.records))
        check("澄清提示不再带上待清理记录的范围", any_season.notes == [], str(any_season.notes))

        check("其他用户不受影响",
              [r["value"] for r in retrieval.retrieve(
                  BOB, "红牛", mode="quick_question", season=2025).records] == ["Red Bull Racing"])
        check("没有来源会话的记录不受影响",
              [r["value"] for r in retrieval.retrieve(
                  ALICE, "轮胎", mode="quick_question").records] == ["中性胎"])
        check("管理列表仍能看到这条记录",
              any(r["id"] == from_a.record["id"] for r in user_control.list_for_user(ALICE)))
    finally:
        store.delete_memories_by_session = original_delete

    after = retrieval.retrieve(ALICE, "红牛", mode="quick_question", season=2025)
    check("重试成功后记录已删除",
          after.records == []
          and store.get_memory(from_a.record["id"], ALICE, include_expired=True) is None)
    check("重试成功后任务已移除", store.list_cleanup_tasks(ALICE) == [])
    check("其他会话的记录仍在", store.get_memory(from_b.record["id"], ALICE) is not None)


def test_unknown_cleanup_state_skips_injection():
    print("test_unknown_cleanup_state_skips_injection")
    write_pref(ALICE, "红牛", "Red Bull Racing", source_session_id="sess_X")

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    original_list = store.list_cleanup_tasks
    store.list_cleanup_tasks = boom
    try:
        result = retrieval.retrieve(ALICE, "红牛", mode="quick_question")
        check("队列读不到时不注入且不抛", result.records == [] and result.notes == [])
    finally:
        store.list_cleanup_tasks = original_list

    original_run = store.run_cleanup_tasks
    store.run_cleanup_tasks = boom
    try:
        result = retrieval.retrieve(ALICE, "红牛", mode="quick_question")
        check("清理任务跑不起来时不注入且不抛", result.records == [] and result.notes == [])
    finally:
        store.run_cleanup_tasks = original_run

    check("恢复正常后照常注入",
          [r["value"] for r in retrieval.retrieve(
              ALICE, "红牛", mode="quick_question").records] == ["Red Bull Racing"])


TESTS = (
    test_switch_off_touches_nothing,
    test_mode_and_history_matching,
    test_scope_conflict_and_validity,
    test_status_filters,
    test_budget_and_limit,
    test_failure_and_unknown_owner,
    test_fact_injection_and_evidence,
    test_base_renders_block,
    test_override_filter,
    test_orchestrator_wiring,
    test_refilter_after_final_confirmation,
    test_quick_gets_confirmed_race,
    test_budget_hard_cap,
    test_decision_cached_within_request,
    test_queued_cleanup_sessions_are_not_injected,
    test_unknown_cleanup_state_skips_injection,
)


def run_isolated(fn) -> None:
    original_db = store.DB_PATH
    keys = ("F1_MEMORY_LONG_TERM", "F1_MEMORY_MAX_TOKENS", "F1_MEMORY_MAX_RECORDS")
    original_env = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as tmp:
        store.DB_PATH = Path(tmp) / "test_injection.db"
        os.environ["F1_MEMORY_LONG_TERM"] = "on"
        os.environ.pop("F1_MEMORY_MAX_TOKENS", None)
        os.environ.pop("F1_MEMORY_MAX_RECORDS", None)
        try:
            fn()
        finally:
            store.DB_PATH = original_db
            for k, v in original_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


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
