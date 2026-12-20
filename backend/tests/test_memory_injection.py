"""M1-3 回归测试：长期记忆的检索与注入。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_memory_injection.py
"""

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from backend.agents.base import AgentOutput, BaseAgent
from backend.harness import orchestrator as orch
from backend.memory import long_term_store as store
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
        owner, entity, attribute, value, f"我说的{entity}是{value}",
        source=USER, **kwargs,
    )


class _CaptureAgent:
    """记录收到的 context，不真正调用模型。"""

    def __init__(self, sink: dict):
        self.sink = sink

    async def run(self, context, event_queue=None, force_first_tool_call=None):
        self.sink["context"] = context
        return AgentOutput(agent_name="race_context", data={}, raw_text="ok", tool_evidence=[])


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
        check("检索返回空", retrieval.retrieve(ALICE, "分析红牛") == [])
        d = write_pref(ALICE, "红牛", "Red Bull Racing")
        check("写入被拒绝", d.rejected and "开关已关闭" in d.reason, d.reason)
        check("没有读取存储", called["read"] is False)
    finally:
        store.list_injectable = original


# ---- 2. 跨会话命中、用户隔离与无关问题 ----

def test_cross_session_hit_and_isolation():
    print("test_cross_session_hit_and_isolation")
    d = write_pref(ALICE, "红牛", "Red Bull Racing")
    check("写入成功", d.accepted and d.status == ACTIVE, d.reason)

    records = retrieval.retrieve(ALICE, "分析红牛的轮胎策略")
    check("跨会话命中", [r["value"] for r in records] == ["Red Bull Racing"], str(records))

    block = retrieval.render_memory_block(records)
    check("注入块带来源会话", "sess_abc" in block, block)
    check("注入块带日期", d.record["created_at"][:10] in block, block)
    check("注入块声明当前说法优先", "当前对话中的明确说法优先" in block, block)
    check("注入块标明种类", "个人偏好" in block, block)

    check("用户 B 不受影响", retrieval.retrieve(BOB, "分析红牛的轮胎策略") == [])
    check("无关问题不注入", retrieval.retrieve(ALICE, "什么是 DRS") == [])
    check("历史里的用户消息参与匹配",
          len(retrieval.retrieve(ALICE, "那他的队友呢",
                                 history=[{"role": "user", "content": "分析红牛的轮胎策略"}])) == 1)


# ---- 3. 赛季、轮次与有效期 ----

def test_scope_and_validity():
    print("test_scope_and_validity")
    write_pref(ALICE, "轮胎", "中性胎", attribute="默认", scope={"season": 2025})
    check("赛季不匹配不注入", retrieval.retrieve(ALICE, "轮胎", season=2026) == [])
    check("赛季匹配注入", len(retrieval.retrieve(ALICE, "轮胎", season=2025)) == 1)
    check("赛季未知时不过滤", len(retrieval.retrieve(ALICE, "轮胎")) == 1)

    write_pref(ALICE, "进站", "第20圈", attribute="窗口", scope={"season": 2026, "round": 6})
    check("轮次不匹配不注入",
          retrieval.retrieve(ALICE, "进站", season=2026, round_num=9) == [])
    check("轮次匹配注入",
          len(retrieval.retrieve(ALICE, "进站", season=2026, round_num=6)) == 1)

    store.add_memory(
        ALICE, "红牛", "Racing Bulls", kind=store.KIND_PREFERENCE, status=ACTIVE, source=USER,
        attribute="指代", expires_at=(datetime.now() - timedelta(days=1)).isoformat(),
    )
    check("过期记录不注入", retrieval.retrieve(ALICE, "红牛") == [])


# ---- 4. 待核、已替代、已撤销都不注入 ----

def test_status_filters():
    print("test_status_filters")
    write_pref(ALICE, "红牛", "Red Bull Racing")
    write_pref(ALICE, "红牛", "Racing Bulls", update_intent=guard.UPDATE_INTENT_UNKNOWN)
    check("冲突待核期间不注入", retrieval.retrieve(ALICE, "红牛") == [])

    confirmed = write_pref(ALICE, "红牛", "Racing Bulls",
                           update_intent=guard.UPDATE_INTENT_PERMANENT)
    check("确认后只注入选中值",
          [r["value"] for r in retrieval.retrieve(ALICE, "红牛")] == ["Racing Bulls"])

    store.update_memory(confirmed.record["id"], ALICE, status=store.STATUS_REVOKED)
    check("撤销后不注入", retrieval.retrieve(ALICE, "红牛") == [])


# ---- 5. 条数与 token 预算 ----

def test_budget_and_limit():
    print("test_budget_and_limit")
    for i in range(5):
        write_pref(ALICE, f"车队{i}", f"值{i}")
    text = " ".join(f"车队{i}" for i in range(5))

    check("默认全部注入", len(retrieval.retrieve(ALICE, text)) == 5)

    os.environ["F1_MEMORY_MAX_RECORDS"] = "2"
    check("条数上限生效", len(retrieval.retrieve(ALICE, text)) == 2)
    os.environ.pop("F1_MEMORY_MAX_RECORDS")

    os.environ["F1_MEMORY_MAX_TOKENS"] = "5"
    check("预算过小时一条都不注入", retrieval.retrieve(ALICE, text) == [])
    os.environ["F1_MEMORY_MAX_TOKENS"] = "80"
    limited = retrieval.retrieve(ALICE, text)
    check("预算内只注入部分", 0 < len(limited) < 5, str(len(limited)))
    check("注入块不超过预算",
          retrieval.estimate_tokens(retrieval.render_memory_block(limited)) <= 80)


# ---- 6. 检索失败与归属不明 ----

def test_failure_and_unknown_owner():
    print("test_failure_and_unknown_owner")
    original = store.list_injectable

    def boom(*args, **kwargs):
        raise RuntimeError("数据库坏了")

    store.list_injectable = boom
    try:
        check("检索失败返回空且不抛", retrieval.retrieve(ALICE, "红牛") == [])
    finally:
        store.list_injectable = original

    called = {"read": False}

    def spy(*args, **kwargs):
        called["read"] = True
        return []

    store.list_injectable = spy
    try:
        for owner in (None, "", "   "):
            check(f"归属 {owner!r} 返回空", retrieval.retrieve(owner, "红牛") == [])
        check("归属不明时不读存储", called["read"] is False)
    finally:
        store.list_injectable = original


# ---- 7. 事实也能注入，属性用规范键 ----

def test_fact_injection():
    print("test_fact_injection")
    evidence = {
        "tool": "lookup_race", "source": "Jolpica 赛历", "called_at": "2026-12-18T10:00:00",
        "params": {"season": 2026},
        "result": {"found": True, "season": 2026, "round": 6, "race_name": "Monaco Grand Prix"},
    }
    d = guard.submit_correction(
        ALICE, "Monaco Grand Prix", "轮次", 6, "2026 摩纳哥是第 6 站",
        source=USER, kind=store.KIND_FACT, scope={"season": 2026}, evidence=evidence,
        evidence_check={
            "entity": {"path": "race_name", "equals": "Monaco Grand Prix"},
            "attribute": {"path": "round"},
            "value": {"path": "round", "equals": 6},
            "scope": [{"key": "season", "path": "season", "equals": 2026}],
        },
        source_session_id="sess_fact",
    )
    check("事实写入成功", d.accepted, d.reason)
    records = retrieval.retrieve(ALICE, "分析 Monaco Grand Prix 的策略", season=2026)
    check("事实可注入且属性是规范键",
          len(records) == 1 and records[0]["attribute"] == "round", str(records))
    check("注入块标明比赛事实", "比赛事实" in retrieval.render_memory_block(records))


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
    check("空块不注入",
          "用户长期记忆" not in BaseAgent._build_user_message(
              None, {"task": "任务", "prompt": "问题", "memory_block": ""}))


# ---- 9. 编排器接线 ----

def test_orchestrator_wiring():
    print("test_orchestrator_wiring")
    write_pref(ALICE, "红牛", "Red Bull Racing")

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="quick_question")

    def run_once(sink: dict, owner_id):
        original = (orch.route_intent, orch.AGENT_FACTORIES)
        orch.route_intent = fake_route
        orch.AGENT_FACTORIES = {"race_context": lambda: _CaptureAgent(sink)}
        try:
            async def run():
                async for _ in orch.handle_prompt(
                    "分析红牛的轮胎策略", [], MemoryManager(), owner_id=owner_id
                ):
                    pass
            asyncio.run(run())
        finally:
            orch.route_intent, orch.AGENT_FACTORIES = original

    sink: dict = {}
    run_once(sink, ALICE)
    block = (sink.get("context") or {}).get("memory_block", "")
    check("编排器把记忆块传给 Agent", "Red Bull Racing" in block, block)

    other: dict = {}
    run_once(other, BOB)
    check("别的用户不注入", (other.get("context") or {}).get("memory_block", "") == "")

    original_read = store.list_injectable

    def boom(*args, **kwargs):
        raise RuntimeError("数据库坏了")

    store.list_injectable = boom
    failed: dict = {}
    try:
        run_once(failed, ALICE)
        check("检索失败时继续原有分析",
              (failed.get("context") or {}).get("memory_block", "") == "")
    finally:
        store.list_injectable = original_read


TESTS = (
    test_switch_off_touches_nothing,
    test_cross_session_hit_and_isolation,
    test_scope_and_validity,
    test_status_filters,
    test_budget_and_limit,
    test_failure_and_unknown_owner,
    test_fact_injection,
    test_base_renders_block,
    test_orchestrator_wiring,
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
