"""M1-3d 回归测试：预测轨迹按用户隔离。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_trace_ownership.py
"""

import asyncio
import sys
import tempfile
from pathlib import Path

from backend.agents.base import AgentOutput
from backend.harness import orchestrator as orch
from backend.memory import trace_store
from backend.memory.manager import MemoryManager
from backend.models.schemas import Intent
from backend.tools import strategy_tools

FAILURES: list[str] = []

ALICE = "client_alice"
BOB = "client_bob"

ACTUAL = {
    "year": 2026, "round": 6, "source": "openf1",
    "results": [
        {"driver": "Andrea Kimi Antonelli", "driver_code": "ANT", "team": "Mercedes",
         "position": 1, "status": "Finished", "points": 25, "grid": 1,
         "laps_completed": 78, "gap_to_leader": 0},
        {"driver": "Charles Leclerc", "driver_code": "LEC", "team": "Ferrari",
         "position": 3, "status": "Finished", "points": 15, "grid": 4,
         "laps_completed": 78, "gap_to_leader": 12.4},
    ],
    "strategies": {"LEC": {"stops": 1, "strategy": "一停",
                           "compounds": ["MEDIUM", "HARD"], "pit_laps": [23]}},
}

PREDICTION = {
    "recommended_strategy": "中性胎起步，第20-24圈进站换硬胎，一停",
    "predicted_position": "P3",
}


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def make_trace(owner_id, trace_id, round_num=6, prediction=None):
    return trace_store.save_trace(
        mode="pre_race", season=2026, round_num=round_num, prompt="分析 2026 摩纳哥",
        state={"driver": "Charles Leclerc"}, agent_outputs={},
        final_prediction=PREDICTION if prediction is None else prediction,
        trace_id=trace_id, owner_id=owner_id,
    )


def _run_post_race(owner_id, prompt="复盘 2026 摩纳哥"):
    """跑一次赛后复盘，返回（对比卡, 交给总结 Agent 的任务文本）。"""
    events: list[dict] = []
    sink: dict = {}

    async def fake_resolve(season, prompt):
        return {"round": 6, "race_name": "Monaco Grand Prix"}

    async def fake_actual(season, round_num):
        return ACTUAL

    class _Synth:
        async def run(self, context, event_queue=None, force_first_tool_call=None):
            sink["task"] = context.get("task", "")
            return AgentOutput(agent_name="synthesis", data={}, raw_text="ok", tool_evidence=[])

    original = (orch._resolve_race_from_prompt, strategy_tools._load_actual_race_result,
                orch.AGENT_FACTORIES)
    orch._resolve_race_from_prompt = fake_resolve
    strategy_tools._load_actual_race_result = fake_actual
    orch.AGENT_FACTORIES = {"synthesis": lambda: _Synth()}
    try:
        async def run():
            async for ev in orch._run_post_race(
                Intent(mode="post_race", season=2026, round=6), prompt,
                asyncio.Queue(), MemoryManager(), owner_id=owner_id,
            ):
                events.append(ev)
        asyncio.run(run())
    finally:
        (orch._resolve_race_from_prompt, strategy_tools._load_actual_race_result,
         orch.AGENT_FACTORIES) = original

    card = next((e.get("comparison") for e in events if e.get("type") == "comparison_card"), {})
    return card or {}, sink.get("task", "")


# ---- 1. 存储层：保存、列出、加载都带归属 ----

def test_store_ownership():
    print("test_store_ownership")
    a = make_trace(ALICE, "t_alice")
    b = make_trace(BOB, "t_bob")
    legacy = make_trace(None, "t_legacy")

    check("保存时写入归属", trace_store.load_trace(a)["owner_id"] == ALICE)
    check("无归属轨迹 owner 为空", trace_store.load_trace(legacy)["owner_id"] is None)

    def ids(owner):
        return [t["trace_id"] for t in trace_store.list_traces_for_owner(owner)]

    check("只列出本人轨迹", ids(ALICE) == [a], str(ids(ALICE)))
    check("他人看不到", ids(BOB) == [b], str(ids(BOB)))
    for owner in (None, "", "   "):
        check(f"归属 {owner!r} 返回空", ids(owner) == [])
    check("无归属轨迹不作为任何人的预测",
          all(legacy not in ids(o) for o in (ALICE, BOB)))

    check("按归属加载", trace_store.load_trace_for_owner(a, ALICE) is not None)
    check("他人加载不到", trace_store.load_trace_for_owner(a, BOB) is None)
    check("无归属轨迹加载不到", trace_store.load_trace_for_owner(legacy, ALICE) is None)
    check("归属不明加载不到", trace_store.load_trace_for_owner(a, None) is None)


# ---- 2. 回填校验归属 ----

def test_backfill_ownership():
    print("test_backfill_ownership")
    a = make_trace(ALICE, "t_alice")
    legacy = make_trace(None, "t_legacy")

    check("他人回填被拒", trace_store.backfill_outcome(a, ACTUAL, 0.5, BOB) is False)
    record = trace_store.load_trace(a)
    check("被拒后轨迹未被改动",
          record.get("actual_outcome") is None and record.get("reward") is None)
    check("本人回填成功", trace_store.backfill_outcome(a, ACTUAL, 0.5, ALICE) is True)
    check("回填内容写入", trace_store.load_trace(a)["reward"] == 0.5)
    check("无归属轨迹不写给个人", trace_store.backfill_outcome(legacy, ACTUAL, 0.5, ALICE) is False)
    check("脚本只回填无归属轨迹", trace_store.backfill_outcome(legacy, ACTUAL, 0.2, None) is True)

    try:
        trace_store.backfill_outcome("不存在", ACTUAL, 0.1, ALICE)
        check("不存在的轨迹报错", False)
    except FileNotFoundError:
        check("不存在的轨迹报错", True)


# ---- 3. 准确率统计按归属 ----

def test_accuracy_scoped():
    print("test_accuracy_scoped")
    a = make_trace(ALICE, "t_alice")
    make_trace(BOB, "t_bob")
    trace_store.backfill_outcome(a, ACTUAL, 1.0, ALICE)

    mine = trace_store.compute_accuracy(2026, owner_id=ALICE)
    check("个人准确率只算本人", mine["total_traces"] == 1 and mine["backfilled"] == 1, str(mine))
    other = trace_store.compute_accuracy(2026, owner_id=BOB)
    check("他人准确率不含我的", other["backfilled"] == 0, str(other))
    check("归属不明返回空", trace_store.compute_accuracy(2026, owner_id="")["total"] == 0)
    check("评测口径仍统计全部", trace_store.compute_accuracy(2026)["total_traces"] == 2)


# ---- 4. 赛后复盘按归属隔离 ----

def test_post_race_isolation():
    print("test_post_race_isolation")
    a = make_trace(ALICE, "t_alice")

    card_b, task_b = _run_post_race(BOB)
    check("B 看不到 A 的预测", card_b.get("has_prediction") is False, str(card_b))
    check("B 的对比卡不含 A 的轨迹", "trace_id" not in card_b and "reward" not in card_b)
    check("B 的总结不含 A 的预测", "没有这场比赛的历史 Agent 预测" in task_b, task_b[:60])
    check("A 的轨迹未被修改", trace_store.load_trace(a).get("actual_outcome") is None)
    check("B 仍能看到公开赛果", card_b.get("actual", {}).get("results"))

    card_a, task_a = _run_post_race(ALICE)
    check("A 找到自己的预测",
          card_a.get("has_prediction") is True and card_a.get("trace_id") == a, str(card_a))
    check("A 的总结带上自己的预测", "Agent 之前的预测" in task_a, task_a[:60])
    check("A 的轨迹被回填", trace_store.load_trace(a).get("actual_outcome") is not None)

    b = make_trace(BOB, "t_bob")
    card_b2, _ = _run_post_race(BOB)
    check("B 有自己的预测时只匹配本人", card_b2.get("trace_id") == b, str(card_b2))


def test_ownerless_and_anonymous():
    print("test_ownerless_and_anonymous")
    make_trace(None, "t_legacy")

    card_a, _ = _run_post_race(ALICE)
    check("无归属旧轨迹不作为个人预测", card_a.get("has_prediction") is False, str(card_a))
    card_anon, _ = _run_post_race(None)
    check("匿名请求拿不到预测", card_anon.get("has_prediction") is False, str(card_anon))


# ---- 5. /api/traces 只返回本人轨迹 ----

def test_api_traces_endpoint():
    print("test_api_traces_endpoint")
    import backend.main as main

    a = make_trace(ALICE, "t_alice")
    make_trace(BOB, "t_bob")

    mine = asyncio.run(main.list_traces(season=None, _=None, client_id=ALICE))
    check("接口只返回本人轨迹", [t["trace_id"] for t in mine["traces"]] == [a], str(mine))
    anon = asyncio.run(main.list_traces(season=None, _=None, client_id=None))
    check("归属不明返回空", anon["traces"] == [] and anon["accuracy"] == {"total": 0}, str(anon))


TESTS = (
    test_store_ownership,
    test_backfill_ownership,
    test_accuracy_scoped,
    test_post_race_isolation,
    test_ownerless_and_anonymous,
    test_api_traces_endpoint,
)


def run_isolated(fn) -> None:
    original = trace_store.TRACE_DIR
    with tempfile.TemporaryDirectory() as tmp:
        trace_store.TRACE_DIR = Path(tmp)
        try:
            fn()
        finally:
            trace_store.TRACE_DIR = original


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
