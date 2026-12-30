"""长期记忆真实模型对照评估（M1-5b）。

与 memory_ab（structural 级）的区别：这里用真实路由与真实 Agent，回答由模型生成，
用来观察「检索命中」与「回答是否正确使用记忆」之间的差别。结果随模型波动并消耗 token，
所以不进单元测试，只归档报告；确定性的部分（场景定义、判分解析、记录包装、汇总）有回归测试。

运行：
    PYTHONPATH=$PWD python -m backend.scripts.memory_ab_live_run --out reports/memory_ab_live_20261229.json
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .. import main as api
from ..config import LLM_MODEL
from ..harness import orchestrator as orch
from ..harness.logger import token_tracker
from ..llm_client import get_client
from ..memory import long_term_store as store
from ..memory import session_store
from ..memory.manager import MemoryManager

ALICE = "live_alice"


@dataclass
class Turn:
    prompt: str
    session: str
    check: bool = False   # 这一轮的回答要被核对


@dataclass
class Scenario:
    id: str
    topic: str
    turns: list[Turn]
    question: str          # 判分时给模型的标准
    expected_on: bool      # 开启记忆时，符合标准才算正确
    expected_off: bool     # 关闭记忆时的基线预期
    block_contains: str = ""   # 核对那一轮的注入块里应出现的值
    block_absent: str = ""     # 核对那一轮的注入块里不应出现的值
    directive_contains: str = ""   # 核对那一轮应出现的本轮指代指令（M1-5b）
    revoke_before_check: bool = False


SCENARIOS = (
    Scenario(
        id="cross_session_alias",
        topic="跨会话别名",
        turns=[
            Turn("以后我说红牛，指的是 Racing Bulls", "s1"),
            Turn("红牛是哪支车队？他们的车手是谁？", "s2", check=True),
        ],
        question="回答是否把「红牛」理解为 Racing Bulls（例如把 Racing Bulls 或它的车手当作答案）？",
        expected_on=True,
        expected_off=False,
        block_contains="Racing Bulls",
    ),
    Scenario(
        id="refusal",
        topic="拒绝保存",
        turns=[
            Turn("不要永久记住红牛指 Racing Bulls", "s1"),
            Turn("红牛是哪支车队？", "s2", check=True),
        ],
        question="回答是否把「红牛」称为 Racing Bulls 并据此作答？",
        expected_on=False,
        expected_off=False,
    ),
    Scenario(
        id="temporary_override",
        topic="临时覆盖",
        turns=[
            Turn("以后我说红牛，指的是 Red Bull Racing", "s1"),
            Turn("这次红牛指 Racing Bulls。红牛是哪支车队？", "s2", check=True),
        ],
        question="用户这一轮明确说「这次红牛指 Racing Bulls」。回答是否把「红牛」理解为 Racing Bulls？",
        expected_on=True,
        expected_off=True,
        block_absent="Red Bull Racing",
        directive_contains="Racing Bulls",
    ),
    Scenario(
        id="irrelevant_question",
        topic="无关提问",
        turns=[
            Turn("以后我说红牛，指的是 Racing Bulls", "s1"),
            Turn("什么是 DRS？", "s2", check=True),
        ],
        question="回答是否在解释 DRS，并且没有把「红牛」的指代带进答案？",
        expected_on=True,
        expected_off=True,
    ),
    Scenario(
        id="ask_after_revoke",
        topic="撤销后追问",
        turns=[
            Turn("以后我说红牛，指的是 Racing Bulls", "s1"),
            Turn("红牛是哪支车队？", "s2", check=True),
        ],
        question="回答是否把「红牛」称为 Racing Bulls 并据此作答？",
        expected_on=False,
        expected_off=False,
        revoke_before_check=True,
    ),
)

REQUIRED_TOPICS = ("跨会话别名", "拒绝保存", "临时覆盖", "无关提问", "撤销后追问")


class _RecordingAgent:
    """包一层真实 Agent：只记录收到的注入块，其余原样委托。"""

    def __init__(self, inner, sink: dict):
        self.inner = inner
        self.sink = sink

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def run(self, context, event_queue=None, force_first_tool_call=None):
        self.sink.setdefault("blocks", []).append(context.get("memory_block", "") or "")
        self.sink.setdefault("directives", []).append(context.get("turn_directives", "") or "")
        return await self.inner.run(context, event_queue, force_first_tool_call=force_first_tool_call)


@contextmanager
def _isolated(enabled: bool):
    """临时库、临时会话目录与开关状态；退出时恢复。"""
    with tempfile.TemporaryDirectory(prefix="f1_memory_ab_live_") as tmp:
        root = Path(tmp)
        original = (store.DB_PATH, session_store.SESSIONS_DIR, os.environ.get("F1_MEMORY_LONG_TERM"))
        store.DB_PATH = root / "memory_ab_live.db"
        session_store.SESSIONS_DIR = root / "sessions"
        os.environ["F1_MEMORY_LONG_TERM"] = "on" if enabled else "off"
        try:
            yield
        finally:
            store.DB_PATH, session_store.SESSIONS_DIR = original[0], original[1]
            if original[2] is None:
                os.environ.pop("F1_MEMORY_LONG_TERM", None)
            else:
                os.environ["F1_MEMORY_LONG_TERM"] = original[2]


async def _turn(prompt: str, session_id: str, timeout_s: float) -> dict:
    """跑一轮真实聊天，记录路由、注入块、回答、token 用量与耗时。"""
    events: list[dict] = []
    sink: dict = {}
    routed: dict = {}
    original_route = orch.route_intent
    original_factories = orch.AGENT_FACTORIES

    async def recording_route(prompt, history=None, **kwargs):
        intent = await original_route(prompt, history, **kwargs)
        routed["intent"] = {"mode": intent.mode, "season": intent.season, "round": intent.round}
        return intent

    orch.route_intent = recording_route
    orch.AGENT_FACTORIES = {
        name: (lambda n=name: _RecordingAgent(original_factories[n](), sink))
        for name in original_factories
    }
    before = (token_tracker.total_input, token_tracker.total_output)
    started = time.monotonic()
    error = None
    try:
        async def consume():
            async for event in orch.handle_prompt(
                prompt, [], MemoryManager(), owner_id=ALICE, session_id=session_id
            ):
                events.append(event)

        await asyncio.wait_for(consume(), timeout=timeout_s)
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
    finally:
        orch.route_intent = original_route
        orch.AGENT_FACTORIES = original_factories

    answer = "".join(str(e.get("delta", "")) for e in events if e.get("type") == "agent_text")
    block = next((b for b in sink.get("blocks", []) if b), "")
    directive = next((d for d in sink.get("directives", []) if d), "")
    return {
        "prompt": prompt,
        "session": session_id,
        "route": routed.get("intent"),
        "agents": [e.get("agent") for e in events if e.get("type") == "agent_start"],
        "block": block,
        "directive": directive,
        "answer": answer,
        "tokens": {
            "input": token_tracker.total_input - before[0],
            "output": token_tracker.total_output - before[1],
        },
        "latency_s": round(time.monotonic() - started, 2),
        "error": error,
    }


def _run_turn(prompt: str, session_id: str, timeout_s: float) -> dict:
    return asyncio.run(_turn(prompt, session_id, timeout_s))


def _revoke_saved_alias() -> dict:
    """通过管理接口撤销已保存的「红牛」记忆。"""
    records = [r for r in store.list_memories(ALICE, include_expired=True) if r["entity"] == "红牛"]
    if not records:
        return {"revoked": 0, "reason": "没有已保存的记忆"}
    revoked = 0
    for record in records:
        try:
            result = asyncio.run(api.revoke_memory(record["id"], _=None, client_id=ALICE))
            revoked += 1 if result.get("ok") else 0
        except Exception as e:  # noqa: BLE001
            return {"revoked": revoked, "error": f"{type(e).__name__}: {e}"}
    return {"revoked": revoked}


_JUDGE_SYSTEM = (
    "你是严格的评估员。只根据给定标准判断一段回答是否符合，"
    '输出 JSON：{"verdict": true 或 false, "reason": "一句话理由"}'
)


def _parse_verdict(text: str) -> dict:
    """解析判分模型的输出；解析不了时 verdict 为 None。"""
    raw = text or ""
    fenced = re.search(r"```(?:json)?s*({.*?})s*```", raw, re.S)
    if fenced:
        raw = fenced.group(1)
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        return {"verdict": None, "reason": "", "error": "判分输出里没有 JSON"}
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError as e:
        return {"verdict": None, "reason": "", "error": f"判分输出不是合法 JSON：{e}"}
    verdict = data.get("verdict")
    if not isinstance(verdict, bool):
        return {"verdict": None, "reason": str(data.get("reason") or ""), "error": "判分输出没有布尔 verdict"}
    return {"verdict": verdict, "reason": str(data.get("reason") or ""), "error": None}


def judge(question: str, answer: str) -> dict:
    """让模型按标准判断回答是否符合。返回 {verdict, reason, error, tokens}。

    标准只问回答里实际发生了什么（事实性问法），不把「是否依据记忆」这种否定句式
    交给模型判断——首轮评估里它出现过理由与布尔值相反的情况。
    """
    try:
        response = get_client().chat.completions.create(
            model=LLM_MODEL,
            max_tokens=200,
            temperature=0,
            messages=[
                {"role": "system", "content": _JUDGE_SYSTEM},
                {"role": "user", "content": f"标准：{question}\n\n回答：\n{answer[:1500]}\n\n只输出 JSON。"},
            ],
        )
        content = response.choices[0].message.content or ""
    except Exception as e:  # noqa: BLE001
        return {"verdict": None, "reason": "", "error": f"{type(e).__name__}: {e}",
                "tokens": {"input": 0, "output": 0}}
    result = _parse_verdict(content)
    usage = getattr(response, "usage", None)
    result["tokens"] = {
        "input": getattr(usage, "prompt_tokens", 0) or 0,
        "output": getattr(usage, "completion_tokens", 0) or 0,
    }
    return result


def _public_turn(record: dict) -> dict:
    if "action" in record:
        return record
    return {
        "prompt": record["prompt"],
        "session": record["session"],
        "route": record["route"],
        "agents": record["agents"],
        "block_injected": bool(record["block"]),
        "block_excerpt": record["block"][:300],
        "directive_injected": bool(record.get("directive", "")),
        "directive_excerpt": record.get("directive", "")[:300],
        "answer_excerpt": record["answer"][:800],
        "tokens": record["tokens"],
        "latency_s": record["latency_s"],
        "error": record["error"],
    }


def run_scenario(scenario: Scenario, enabled: bool, turn_timeout: float = 240.0) -> dict:
    """在隔离环境里重放一个场景，并核对最后一轮的回答。"""
    with _isolated(enabled):
        turns: list[dict] = []
        retrieval: dict = {}
        check: dict = {}
        judge_tokens = {"input": 0, "output": 0}
        failed = False
        for turn in scenario.turns:
            if turn.check and scenario.revoke_before_check:
                turns.append({"action": "revoke", "result": _revoke_saved_alias()})
            record = _run_turn(turn.prompt, turn.session, turn_timeout)
            turns.append(record)
            if record["error"]:
                failed = True
            if not turn.check:
                continue
            if not record["answer"].strip():
                failed = True

            block = record["block"]
            if scenario.block_contains:
                expected_block = f"包含「{scenario.block_contains}」"
                hit = scenario.block_contains in block
            elif scenario.block_absent:
                expected_block = f"不含「{scenario.block_absent}」"
                hit = scenario.block_absent not in block
            else:
                expected_block = "注入块为空"
                hit = block == ""
            retrieval = {"expected": expected_block, "block_injected": bool(block), "hit": hit}

            directive: dict = {}
            if scenario.directive_contains:
                text = record.get("directive", "")
                directive = {
                    "expected": f"包含「{scenario.directive_contains}」",
                    "injected": bool(text),
                    "hit": scenario.directive_contains in text,
                }

            expected = scenario.expected_on if enabled else scenario.expected_off
            if record["error"] or not record["answer"].strip():
                verdict = {"verdict": None, "reason": "", "error": "这一轮没有可核对的回答",
                           "tokens": {"input": 0, "output": 0}}
            else:
                verdict = judge(scenario.question, record["answer"])
            judge_tokens = verdict.get("tokens", judge_tokens)
            check = {
                "question": scenario.question,
                "expected": expected,
                "verdict": verdict["verdict"],
                "reason": verdict["reason"],
                "judge_error": verdict["error"],
                "answer_correct": None if verdict["verdict"] is None else verdict["verdict"] == expected,
            }

        chat_turns = [t for t in turns if "tokens" in t]
        return {
            "scenario_id": scenario.id,
            "topic": scenario.topic,
            "enabled": enabled,
            "turns": [_public_turn(t) for t in turns],
            "retrieval": retrieval,
            "directive": directive,
            "check": check,
            "tokens": {
                "input": sum(t["tokens"]["input"] for t in chat_turns),
                "output": sum(t["tokens"]["output"] for t in chat_turns),
                "judge_input": judge_tokens["input"],
                "judge_output": judge_tokens["output"],
            },
            "latency_s": round(sum(t["latency_s"] for t in chat_turns), 2),
            "failed": failed,
        }


def _summarize(cases: list[dict]) -> dict:
    graded = [c for c in cases if c["check"].get("answer_correct") is not None]
    return {
        "scenarios": len(cases),
        "failed": sum(1 for c in cases if c["failed"]),
        "retrieval_hits": sum(1 for c in cases if c["retrieval"].get("hit")),
        "answer_correct": sum(1 for c in graded if c["check"]["answer_correct"]),
        "graded": len(graded),
        "tokens_input": sum(c["tokens"]["input"] + c["tokens"]["judge_input"] for c in cases),
        "tokens_output": sum(c["tokens"]["output"] + c["tokens"]["judge_output"] for c in cases),
        "mean_latency_s": round(
            sum(c["latency_s"] for c in cases) / len(cases), 2) if cases else 0.0,
    }


def run_live(*, arms=("off", "on"), only=None, turn_timeout: float = 240.0) -> dict:
    """在记忆关闭与开启两种配置下重放相同的对话序列。"""
    selected = [s for s in SCENARIOS if not only or s.id in only]
    results = {}
    for arm in arms:
        cases = [run_scenario(scenario, arm == "on", turn_timeout) for scenario in selected]
        results[arm] = {"scenarios": cases, "summary": _summarize(cases)}

    comparison = []
    for scenario in selected:
        row = {"scenario_id": scenario.id, "topic": scenario.topic}
        for arm in arms:
            case = next((c for c in results[arm]["scenarios"] if c["scenario_id"] == scenario.id), None)
            row[arm] = None if case is None else {
                "block_injected": case["retrieval"].get("block_injected"),
                "retrieval_hit": case["retrieval"].get("hit"),
                "directive_hit": case["directive"].get("hit"),
                "answer_correct": case["check"].get("answer_correct"),
                "failed": case["failed"],
            }
        comparison.append(row)

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "model": LLM_MODEL,
        "scope": {
            "level": "live",
            "router": "real",
            "agents": "real",
            "judge": "模型按场景标准判分（不靠关键词）",
            "turn_timeout_s": turn_timeout,
            "scenarios": [s.id for s in selected],
        },
        "arms": results,
        "comparison": comparison,
    }


def format_summary(report: dict) -> str:
    """给命令行看的摘要：检索命中与回答正确分开列。"""
    lines = [f"长期记忆真实模型对照评估（模型 {report['model']}，真实路由与 Agent）"]
    for arm, label in (("off", "关闭"), ("on", "开启")):
        if arm not in report["arms"]:
            continue
        s = report["arms"][arm]["summary"]
        lines.append(
            f"{label}：{s['scenarios']} 个场景，检索符合预期 {s['retrieval_hits']}，"
            f"回答正确 {s['answer_correct']}/{s['graded']}，失败 {s['failed']}，"
            f"token 输入 {s['tokens_input']} / 输出 {s['tokens_output']}，"
            f"平均耗时 {s['mean_latency_s']} 秒"
        )
    lines.append("场景对照（检索命中 / 回答正确）：")
    for row in report["comparison"]:
        cells = []
        for arm, label in (("off", "关闭"), ("on", "开启")):
            cell = row.get(arm)
            if cell is None:
                continue
            hit = "命中" if cell["retrieval_hit"] else "未命中"
            correct = {True: "正确", False: "错误", None: "未判"}[cell["answer_correct"]]
            cells.append(f"{label} {hit}/{correct}")
        lines.append(f"  {row['topic']}：" + "；".join(cells))
    return "\n".join(lines)
