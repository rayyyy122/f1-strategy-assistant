"""M0-1 回归测试：追问沿用已确认的比赛上下文、切站清除旧分析结果。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_race_context.py
"""

import asyncio
import sys

from backend.harness import orchestrator as orch
from backend.memory.manager import MemoryManager
from backend.models.schemas import Intent

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def memory_with_race(season: int, round_num: int, race_name: str = "") -> MemoryManager:
    m = MemoryManager()
    m.working.intent = {
        "mode": "pre_race",
        "season": season,
        "round": round_num,
        "race_name": race_name,
        "team": "Ferrari",
        "driver": "Charles Leclerc",
    }
    m.working.set_agent_output("synthesis", {"recommended_strategy": "一停"})
    m.working.race_data = {"circuit": {"circuitName": "Circuit de Monaco"}}
    m.working.final_strategy = {"recommended_strategy": "一停"}
    return m


# ---- 1. 上下文继承（纯函数） ----

def test_inherit_race_context():
    print("test_inherit_race_context")
    prev = {"season": 2026, "round": 8, "race_name": "Monaco Grand Prix"}

    # 路由没给轮次（2026 赛历静态映射失效）→ 沿用上一轮已确认场次
    intent = orch._inherit_race_context(
        Intent(mode="post_race", season=2026, round=None), "那实际结果呢？", prev
    )
    check("post_race 继承轮次", intent.round == 8, f"got {intent.round}")
    check("post_race 继承赛事名", intent.race_name == "Monaco Grand Prix")

    # router 兜底成当前赛季，但上一轮是 2024 且用户没说年份 → 用上一轮赛季
    intent = orch._inherit_race_context(
        Intent(mode="post_race", season=2026, round=None), "那实际结果呢？", {"season": 2024, "round": 8}
    )
    check(
        "未指定年份时沿用上一轮赛季",
        (intent.season, intent.round) == (2024, 8),
        f"got {intent.season} R{intent.round}",
    )

    # 用户明确说了别的年份 → 不继承轮次，交给下游解析或澄清
    intent = orch._inherit_race_context(
        Intent(mode="post_race", season=2024, round=None), "2024 年那站实际结果呢", prev
    )
    check("明确年份时不继承轮次", intent.round is None, f"got {intent.round}")

    # 用户点名另一站 → 不继承轮次
    intent = orch._inherit_race_context(
        Intent(mode="post_race", season=2026, round=None), "那银石那场实际结果呢", prev
    )
    check("点名另一站时不继承轮次", intent.round is None, f"got {intent.round}")

    # follow_up 同样继承
    intent = orch._inherit_race_context(
        Intent(mode="follow_up", season=None, round=None), "如果安全车第15圈出现呢", prev
    )
    check("follow_up 继承", (intent.season, intent.round) == (2026, 8), f"got {intent.season} R{intent.round}")

    # pre_race 是新分析，不继承（缺字段交给 intake 澄清）
    intent = orch._inherit_race_context(
        Intent(mode="pre_race", season=None, round=None), "帮我分析一下策略", prev
    )
    check("pre_race 不继承", (intent.season, intent.round) == (None, None))

    # 没有上一轮上下文时原样返回
    intent = orch._inherit_race_context(Intent(mode="post_race", season=2026), "那实际结果呢", None)
    check("无上一轮上下文时不动", intent.round is None)


# ---- 2. 工作记忆 ----

def test_memory_helpers():
    print("test_memory_helpers")
    m = memory_with_race(2026, 8, "Monaco Grand Prix")
    race = m.get_confirmed_race()
    check("读取已确认比赛", bool(race) and race["season"] == 2026 and race["round"] == 8)

    m.clear_analysis()
    check("清除分析结果", m.working.get_agent_outputs() == {} and not m.working.race_data)
    check("清除后保留比赛上下文", m.get_confirmed_race() is not None)

    m.working.intent = {"mode": "pre_race", "season": 2026, "round": None}
    check("轮次未确认时不返回比赛", m.get_confirmed_race() is None)


def test_switch_detection():
    print("test_switch_detection")
    m = memory_with_race(2026, 8)
    check("同站不清除", orch._clear_analysis_if_switched(m, 2026, 8) is False)
    check("同站保留分析结果", bool(m.working.get_agent_outputs()))
    check("切站清除", orch._clear_analysis_if_switched(m, 2026, 17) is True)
    check("切站后分析结果为空", m.working.get_agent_outputs() == {})


# ---- 3. handle_prompt 顺序：先取上一轮上下文，再路由，且不提前覆盖 ----

def test_handle_prompt_keeps_previous_context():
    print("test_handle_prompt_keeps_previous_context")
    m = memory_with_race(2026, 8, "Monaco Grand Prix")
    seen: dict = {}

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="post_race", season=2026, round=None)

    async def fake_post_race(intent, prompt, event_queue, memory, memory_lookup=None, owner_id=None):
        seen["season"] = intent.season
        seen["round"] = intent.round
        seen["working_intent"] = dict(memory.working.intent or {})
        yield {"type": "comparison_card", "comparison": {}}

    original_route, original_post = orch.route_intent, orch._run_post_race
    orch.route_intent, orch._run_post_race = fake_route, fake_post_race
    try:
        async def run():
            async for _ in orch.handle_prompt("那实际结果呢？", [], m):
                pass

        asyncio.run(run())
    finally:
        orch.route_intent, orch._run_post_race = original_route, original_post

    check("handle_prompt 传入继承后的轮次", seen.get("round") == 8, f"got {seen.get('round')}")
    check("handle_prompt 传入继承后的赛季", seen.get("season") == 2026)
    check(
        "本轮未确认场次前不覆盖上一轮上下文",
        seen.get("working_intent", {}).get("round") == 8,
        f"got {seen.get('working_intent')}",
    )


# ---- 4. post_race：点名了比赛但解析不出来时不静默沿用上一站 ----

def test_post_race_no_silent_inherit():
    print("test_post_race_no_silent_inherit")
    m = memory_with_race(2026, 6, "Monaco Grand Prix")

    async def fake_resolve(season, prompt):
        return None  # 赛历解析失败

    async def fake_missing(extracted):
        return {"field": "race", "label": "比赛", "prompt_hint": "你想复盘哪一场比赛？", "options": []}

    async def run(prompt):
        events = []
        async for ev in orch._run_post_race(
            orch.Intent(mode="post_race", season=2026, round=None), prompt, asyncio.Queue(), m
        ):
            events.append(ev)
        return events

    original_resolve, original_missing = orch._resolve_race_from_prompt, orch._compute_next_missing
    orch._resolve_race_from_prompt, orch._compute_next_missing = fake_resolve, fake_missing
    try:
        named = asyncio.run(run("复盘 2026 英国大奖赛"))
        unnamed = asyncio.run(run("那实际结果呢？"))
    finally:
        orch._resolve_race_from_prompt, orch._compute_next_missing = original_resolve, original_missing

    check(
        "点名比赛但解析失败 → 澄清，不沿用上一站",
        any(e.get("type") == "clarification_needed" for e in named)
        and not any(e.get("type") == "comparison_card" for e in named),
        str([e.get("type") for e in named]),
    )
    check(
        "未点名比赛 → 沿用上一站",
        not any(e.get("type") == "clarification_needed" for e in unnamed),
        str([e.get("type") for e in unnamed]),
    )


# ---- 5. M0-2 记忆生命周期 ----

def test_memory_lifecycle():
    print("test_memory_lifecycle")
    m = memory_with_race(2026, 8)
    check("有分析结果", m.has_analysis() is True)

    m.start_follow_up()
    check("追问保留分析结果", m.has_analysis() and m.turn == "follow_up")
    check("追问保留已确认比赛", m.get_confirmed_race()["round"] == 8)

    m.start_new_analysis()
    check("新分析清空分析结果", m.has_analysis() is False and m.turn == "new_analysis")
    check("新分析保留已确认比赛", m.get_confirmed_race()["round"] == 8)

    m2 = MemoryManager()
    check("新会话无分析结果", m2.has_analysis() is False)
    check("没有 ShortTermMemory 历史副本", not hasattr(m2, "short_term"))


def test_recover_race_from_history():
    print("test_recover_race_from_history")
    history = [
        {"role": "user", "content": "分析 2026 摩纳哥大奖赛的策略"},
        {"role": "agent", "content": "摩纳哥单圈纪录 1:12.909（Hamilton, 2021）"},
    ]

    async def fake_resolve(season, prompt):
        return {"round": 6, "race_name": "Monaco Grand Prix"}

    original = orch._resolve_race_from_prompt
    orch._resolve_race_from_prompt = fake_resolve
    try:
        recovered = asyncio.run(orch._recover_race_from_history(history))
    finally:
        orch._resolve_race_from_prompt = original

    check("从历史恢复场次", recovered == {"season": 2026, "round": 6, "race_name": "Monaco Grand Prix"}, str(recovered))

    empty = asyncio.run(orch._recover_race_from_history([{"role": "user", "content": "你好"}]))
    check("历史里没有比赛时返回 None", empty is None, str(empty))


def test_handle_prompt_restart_recovery():
    print("test_handle_prompt_restart_recovery")
    history = [{"role": "user", "content": "分析 2026 摩纳哥大奖赛的策略"}]
    m = MemoryManager()  # 模拟重启后的空工作记忆
    seen: dict = {}

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="post_race", season=2026, round=None)

    async def fake_resolve(season, prompt):
        return {"round": 6, "race_name": "Monaco Grand Prix"}

    async def fake_post_race(intent, prompt, event_queue, memory, memory_lookup=None, owner_id=None):
        seen["round"] = intent.round
        yield {"type": "comparison_card", "comparison": {}}

    original = (orch.route_intent, orch._resolve_race_from_prompt, orch._run_post_race)
    orch.route_intent, orch._resolve_race_from_prompt, orch._run_post_race = fake_route, fake_resolve, fake_post_race
    try:
        async def run():
            async for _ in orch.handle_prompt("那实际结果呢？", history, m):
                pass

        asyncio.run(run())
    finally:
        orch.route_intent, orch._resolve_race_from_prompt, orch._run_post_race = original

    check("重启后追问沿用历史里的场次", seen.get("round") == 6, f"got {seen.get('round')}")
    check("恢复的场次写回工作记忆", m.get_confirmed_race() is not None)
    check("重启后不恢复分析结果", m.has_analysis() is False)


def test_follow_up_without_analysis_is_degraded():
    print("test_follow_up_without_analysis_is_degraded")
    m = MemoryManager()
    seen: dict = {}

    async def fake_route(prompt, history=None, **kwargs):
        return Intent(mode="follow_up", season=None, round=None)

    async def fake_quick(prompt, event_queue, memory, force_tool=False, history=None, degraded_context=False, memory_lookup=None, mode: str = "quick_question", season=None, round_num=None):
        seen["degraded"] = degraded_context
        yield {"type": "agent_text", "agent": "race_context", "delta": "ok"}

    original = (orch.route_intent, orch._run_quick)
    orch.route_intent, orch._run_quick = fake_route, fake_quick
    try:
        async def run():
            async for _ in orch.handle_prompt("为什么选硬胎？", [], m):
                pass

        asyncio.run(run())
    finally:
        orch.route_intent, orch._run_quick = original

    check("无分析结果时走降级回答", seen.get("degraded") is True, str(seen))
    check("追问回合已标记", m.turn == "follow_up")


if __name__ == "__main__":
    test_inherit_race_context()
    test_memory_helpers()
    test_switch_detection()
    test_handle_prompt_keeps_previous_context()
    test_post_race_no_silent_inherit()
    test_memory_lifecycle()
    test_recover_race_from_history()
    test_handle_prompt_restart_recovery()
    test_follow_up_without_analysis_is_degraded()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} 项失败：")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("全部通过")
