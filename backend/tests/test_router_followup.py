"""M0-6 回归测试：插入快问后的策略追问仍走 follow_up。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_router_followup.py
"""

import asyncio
import sys

from backend.harness import router

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


class _FakeCompletions:
    def __init__(self, called: dict):
        self.called = called

    def create(self, **kwargs):
        self.called["llm"] = True
        raise RuntimeError("测试：不真正调用模型")


class _FakeChat:
    def __init__(self, called: dict):
        self.completions = _FakeCompletions(called)


class _FakeClient:
    def __init__(self, called: dict):
        self.chat = _FakeChat(called)


def route_without_llm(prompt: str, history: list[dict], has_analysis_context: bool):
    """跑真实 route_intent，但把模型调用换成会抛错的替身。

    返回 (intent, 是否走到了 LLM 分支)。模型抛错时 route_intent 会回退 quick_question。
    """
    called: dict = {}
    original = router.get_client
    router.get_client = lambda: _FakeClient(called)
    try:
        intent = asyncio.run(
            router.route_intent(prompt, history, has_analysis_context=has_analysis_context)
        )
    finally:
        router.get_client = original
    return intent, bool(called.get("llm"))


# ---- 1. 判定函数：哪些算策略追问 ----

def test_detector():
    print("test_detector")
    follow_ups = [
        "为什么选硬胎",
        "为什么不选软胎",
        "凭什么换中性胎",
        "为什么用一停",
        "如果安全车在第15圈出现呢",
        "如果下雨呢",
    ]
    for prompt in follow_ups:
        check(f"算策略追问：{prompt}", router._is_strategy_follow_up(prompt))

    knowledge = [
        "什么是 DRS",
        "什么是硬胎",
        "硬胎和软胎有什么区别",
        "为什么轮胎这么重要",
        "为什么 DRS 雨天不能用",
        "DRS 规则是什么",
        "轮胎配方有哪些",
    ]
    for prompt in knowledge:
        check(f"不算策略追问：{prompt}", not router._is_strategy_follow_up(prompt))


# ---- 2. 有分析上下文：追问直接判 follow_up，且不花模型调用 ----

def test_follow_up_with_context():
    print("test_follow_up_with_context")
    history = [
        {"role": "user", "content": "分析 2026 摩纳哥大奖赛法拉利勒克莱尔的轮胎策略"},
        {"role": "agent", "content": "建议中性胎起步，第20-24圈进站换硬胎。"},
        {"role": "user", "content": "什么是 DRS"},
        {"role": "agent", "content": "DRS 是可变尾翼减阻系统。"},
    ]
    intent, used_llm = route_without_llm("为什么选硬胎", history, True)
    check("有分析上下文 → follow_up", intent.mode == "follow_up", f"got {intent.mode}")
    check("命中规则被记录", (intent.params or {}).get("rule") == "strategy_follow_up")
    check("判定不消耗模型调用", used_llm is False)


# ---- 3. 普通知识问答即使有分析上下文也仍走快问路径 ----

def test_knowledge_question_stays_quick():
    print("test_knowledge_question_stays_quick")
    history = [
        {"role": "user", "content": "分析 2026 摩纳哥大奖赛法拉利勒克莱尔的轮胎策略"},
        {"role": "agent", "content": "建议中性胎起步，第20-24圈进站换硬胎。"},
    ]
    intent, used_llm = route_without_llm("什么是 DRS", history, True)
    check("知识问答不走追问规则（落到 LLM 分支）", used_llm is True)
    check("知识问答仍回退快问路径", intent.mode == "quick_question", f"got {intent.mode}")


# ---- 4. 没有分析上下文：不启用这条规则 ----

def test_no_context_does_not_short_circuit():
    print("test_no_context_does_not_short_circuit")
    intent, used_llm = route_without_llm("为什么选硬胎", [], False)
    check("无分析上下文时不走追问规则", used_llm is True)
    check("无分析上下文时回退快问路径", intent.mode == "quick_question", f"got {intent.mode}")


if __name__ == "__main__":
    test_detector()
    test_follow_up_with_context()
    test_knowledge_question_stays_quick()
    test_no_context_does_not_short_circuit()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} 项失败：")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("全部通过")
