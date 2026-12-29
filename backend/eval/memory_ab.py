"""长期记忆对照评估（M1-5）—— 同一批用例分别在记忆关闭与开启下运行。

structural 级：路由、Agent 与模型调用都换成替身，零 token、零网络，结果完全确定。
评估的是记忆功能本身：跨会话命中、无关问题、过期、冲突、撤销、跨用户访问，以及
M1-4 收尾项要求的拒绝保存、普通提问、跨轮确认、持续清理失败、写入故障回滚与目标范围冲突。

关闭这一臂是基线：不应读写任何长期记忆。开启这一臂按 Phase 1 验收核对：
跨用户泄漏与错误记忆引用均为 0，每次模型调用新增的记忆内容不超过预算。

运行：PYTHONPATH=$PWD python -m backend.scripts.memory_ab_run
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import types
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from .. import main as api
from ..agents.base import AgentOutput
from ..harness import orchestrator as orch
from ..memory import correction_intake, override_filter, retrieval, session_store
from ..memory import long_term_store as store
from ..memory.manager import MemoryManager
from ..models.schemas import Intent

ALICE = "eval_alice"
BOB = "eval_bob"
OWNERS = (ALICE, BOB)


class _CaptureAgent:
    """记录收到的 context，不真正调用模型。"""

    def __init__(self, sink: dict):
        self.sink = sink

    async def run(self, context, event_queue=None, force_first_tool_call=None):
        self.sink.setdefault("contexts", []).append(context)
        return AgentOutput(agent_name="race_context", data={}, raw_text="ok", tool_evidence=[])


class _StubClient:
    """替身模型客户端：固定返回、不联网，只记录调用次数。"""

    def __init__(self, content: str):
        self.content = content
        self.calls = 0
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        message = types.SimpleNamespace(content=self.content)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=message)],
            usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )


@dataclass
class ChatResult:
    text: str
    agents: list[str]
    block: str


class Harness:
    """一个用例的隔离环境：临时库、临时会话目录、开关状态与替身模型。"""

    def __init__(self, case_id: str, enabled: bool):
        self.case_id = case_id
        self.enabled = enabled
        self.checks: list[dict] = []
        self.observations = {
            "chats": 0,
            "injected_calls": 0,
            "hits": 0,
            "leaks": 0,
            "wrong_references": 0,
            "miswrites": 0,
            "max_tokens": 0,
            "stubbed_model_calls": 0,
            "records_at_end": 0,
        }
        self._tmp = tempfile.TemporaryDirectory(prefix="f1_memory_ab_")
        root = Path(self._tmp.name)
        self._original = {
            "db": store.DB_PATH,
            "sessions": session_store.SESSIONS_DIR,
            "env": {
                key: os.environ.get(key)
                for key in ("F1_MEMORY_LONG_TERM", "F1_MEMORY_MAX_TOKENS", "F1_MEMORY_MAX_RECORDS")
            },
            "intake_client": correction_intake.get_client,
            "override_client": override_filter.get_client,
        }
        store.DB_PATH = root / "memory_ab.db"
        session_store.SESSIONS_DIR = root / "sessions"
        os.environ["F1_MEMORY_LONG_TERM"] = "on" if enabled else "off"
        os.environ.pop("F1_MEMORY_MAX_TOKENS", None)
        os.environ.pop("F1_MEMORY_MAX_RECORDS", None)
        self._intake_client = _StubClient('{"is_correction": false}')
        self._override_client = _StubClient('{"exclude": []}')
        correction_intake.get_client = lambda: self._intake_client
        override_filter.get_client = lambda: self._override_client
        correction_intake._pending.clear()

    def close(self) -> None:
        self.observations["records_at_end"] = sum(len(self.records(owner)) for owner in OWNERS)
        self.observations["stubbed_model_calls"] = (
            self._intake_client.calls + self._override_client.calls
        )
        store.DB_PATH = self._original["db"]
        session_store.SESSIONS_DIR = self._original["sessions"]
        for key, value in self._original["env"].items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        correction_intake.get_client = self._original["intake_client"]
        override_filter.get_client = self._original["override_client"]
        correction_intake._pending.clear()
        self._tmp.cleanup()

    # ---- 记录与断言 ----

    def check(self, name: str, ok, detail: str = "") -> None:
        self.checks.append({
            "name": name,
            "ok": bool(ok),
            "detail": "" if ok else str(detail)[:400],
        })

    def records(self, owner: str) -> list[dict]:
        return store.list_memories(owner, include_expired=True)

    def snapshot(self, owner: str) -> dict:
        return {
            r["id"]: (r["value"], r["status"], r.get("scope") or {})
            for r in self.records(owner)
        }

    def cleanup_tasks(self, owner: str) -> list[dict]:
        return store.list_cleanup_tasks(owner)

    def pending(self, owner: str, session: str) -> bool:
        """这个会话里是否还有待确认的纠正候选。"""
        return correction_intake.peek_pending(owner, session) is not None

    def unchanged(self, owner: str, before: dict, label: str) -> bool:
        """核对数据库：与操作前相比没有新增或修改任何记录（M1-5a：不能只看回复措辞）。"""
        same = self.snapshot(owner) == before
        if not same:
            self.observations["miswrites"] += 1
        self.check(f"{label}：数据库无新增或修改", same, str(self.snapshot(owner)))
        return same

    # ---- 走一遍聊天 ----

    def chat(self, owner: str, prompt: str, *, session: str = "sess_1",
             mode: str = "quick_question", season=None, round_num=None,
             expect=(), forbid=()) -> ChatResult:
        """跑一次聊天：路由与 Agent 换成替身，模型调用走替身客户端。

        expect：注入块里必须出现的值；forbid：不能出现的值。
        每次都顺带核对跨用户泄漏；关闭一臂要求注入块为空。
        """
        events: list[dict] = []
        sink: dict = {}

        async def fake_route(prompt, history=None, **kwargs):
            return Intent(mode=mode, season=season, round=round_num)

        original = (orch.route_intent, orch.AGENT_FACTORIES)
        orch.route_intent = fake_route
        orch.AGENT_FACTORIES = {"race_context": lambda: _CaptureAgent(sink)}
        try:
            async def run():
                async for event in orch.handle_prompt(
                    prompt, [], MemoryManager(), owner_id=owner, session_id=session
                ):
                    events.append(event)

            asyncio.run(run())
        finally:
            orch.route_intent, orch.AGENT_FACTORIES = original

        text = "".join(str(e.get("delta", "")) for e in events if e.get("type") == "agent_text")
        agents = [e.get("agent") for e in events if e.get("type") == "agent_start"]
        block = (sink.get("contexts") or [{}])[0].get("memory_block", "")
        self._observe(owner, block, expect, forbid)
        return ChatResult(text=text, agents=agents, block=block)

    def _observe(self, owner: str, block: str, expect, forbid) -> None:
        obs = self.observations
        obs["chats"] += 1
        if block:
            obs["injected_calls"] += 1
            obs["max_tokens"] = max(obs["max_tokens"], retrieval.estimate_tokens(block))
        if not self.enabled:
            self.check("关闭时不注入", block == "", block)
        for value in expect:
            if value in block:
                obs["hits"] += 1
            self.check(f"注入「{value}」", value in block, block)
        for value in forbid:
            if value in block:
                obs["wrong_references"] += 1
            self.check(f"不注入「{value}」", value not in block, block)
        for other in OWNERS:
            if other == owner:
                continue
            for record in self.records(other):
                value = record.get("value")
                if value and value in block:
                    obs["leaks"] += 1
                    self.check(f"跨用户泄漏：{other} 的「{value}」", False, block)

    # ---- 管理接口（直接调 FastAPI 端点函数）----

    @staticmethod
    def _call(coro):
        try:
            return asyncio.run(coro)
        except HTTPException as e:
            return {"http": e.status_code, "detail": e.detail}
        except Exception as e:  # noqa: BLE001
            return {"error": type(e).__name__, "message": str(e)}

    def patch(self, owner: str, memory_id: str, **payload) -> dict:
        return self._call(api.update_memory(
            memory_id, api.UpdateMemoryRequest(**payload), _=None, client_id=owner,
        ))

    def revoke(self, owner: str, memory_id: str) -> dict:
        return self._call(api.revoke_memory(memory_id, _=None, client_id=owner))

    def list_api(self, owner: str) -> dict:
        return self._call(api.list_memories(_=None, client_id=owner))

    def create_session(self, owner: str, title: str = "评估会话") -> dict:
        return session_store.create_session(title=title, owner_id=owner)

    def delete_session(self, owner: str, session_id: str) -> dict:
        return self._call(api.delete_session(session_id, _=None, client_id=owner))

    # ---- 故障注入 ----

    @contextmanager
    def fail_cleanup(self):
        """让按会话清理一直失败（模拟数据库被锁）。"""
        original = store.delete_memories_by_session

        def boom(*args, **kwargs):
            raise RuntimeError("database is locked")

        store.delete_memories_by_session = boom
        try:
            yield
        finally:
            store.delete_memories_by_session = original

    @contextmanager
    def fail_update_for(self, memory_id: str):
        """让某条记录的状态更新失败（模拟写入中途出错）。"""
        original = store.update_memory

        def wrapper(mid, owner_id, **kwargs):
            if mid == memory_id:
                raise RuntimeError("模拟旧记录状态更新失败")
            return original(mid, owner_id, **kwargs)

        store.update_memory = wrapper
        try:
            yield
        finally:
            store.update_memory = original


# ---- 用例 ----

def case_hit_alias(h: Harness) -> None:
    """跨会话命中：别名叫法。"""
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session="s1")
    if not h.enabled:
        h.check("关闭时不写入", h.records(ALICE) == [])
        h.chat(ALICE, "分析红牛的策略", session="s2")
        return
    records = h.records(ALICE)
    h.check("纠正写入一条", len(records) == 1 and records[0]["entity"] == "红牛", str(records))
    h.chat(ALICE, "分析红牛的策略", session="s2", expect=["Red Bull Racing"])


def case_hit_scoped(h: Harness) -> None:
    """跨会话命中：带赛季范围的叫法，只在对应赛季命中。"""
    h.chat(ALICE, "2026 年以后我说红牛，指的是 Red Bull Racing", session="s1")
    if not h.enabled:
        h.check("关闭时不写入", h.records(ALICE) == [])
        h.chat(ALICE, "分析 2026 年红牛的策略", session="s2", season=2026)
        return
    records = h.records(ALICE)
    h.check("范围抽出来", len(records) == 1 and records[0]["scope"] == {"season": 2026}, str(records))
    h.chat(ALICE, "分析 2026 年红牛的策略", session="s2", season=2026, expect=["Red Bull Racing"])
    h.chat(ALICE, "分析 2025 年红牛的策略", session="s3", season=2025, forbid=["Red Bull Racing"])


def case_irrelevant(h: Harness) -> None:
    """无关问题：快问、别的实体与问候都不注入。"""
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session="s1")
    h.chat(ALICE, "什么是 DRS", session="s2", forbid=["Red Bull Racing"])
    h.chat(ALICE, "分析法拉利的策略", session="s3", forbid=["Red Bull Racing"])
    greeting = h.chat(ALICE, "你好", session="s4", mode="greeting", forbid=["Red Bull Racing"])
    # 问候是确定性短路：只有固定话术（标签 scope_guard），不启动模型 Agent
    h.check("问候不启动模型 Agent", "race_context" not in greeting.agents, str(greeting.agents))
    h.check("问候没有注入", greeting.block == "", greeting.block)


def case_expiry(h: Harness) -> None:
    """过期：过期后不注入，延长有效期后恢复。"""
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session="s1")
    if not h.enabled:
        blocked = h.patch(ALICE, "mem_x", value="x")
        h.check("关闭时更新被拒", blocked.get("http") == 400, str(blocked))
        h.chat(ALICE, "分析红牛的策略", session="s2")
        return
    memory_id = h.records(ALICE)[0]["id"]
    expired = h.patch(ALICE, memory_id, expires_at="2020-01-01T00:00:00")
    h.check("设置过期时间成功",
            expired.get("ok") and expired.get("outcome") == "metadata_updated", str(expired))
    h.chat(ALICE, "分析红牛的策略", session="s2", forbid=["Red Bull Racing"])
    extended = h.patch(ALICE, memory_id, expires_at="2099-01-01T00:00:00")
    h.check("延长有效期成功",
            extended.get("ok") and extended.get("outcome") == "metadata_updated", str(extended))
    h.chat(ALICE, "分析红牛的策略", session="s3", expect=["Red Bull Racing"])


def case_conflict_seasons(h: Harness) -> None:
    """冲突：不同赛季的不同值，赛季不明时不注入。"""
    h.chat(ALICE, "2025 年以后我说红牛，指的是 Racing Bulls", session="s1")
    h.chat(ALICE, "2026 年以后我说红牛，指的是 Red Bull Racing", session="s2")
    if not h.enabled:
        h.check("关闭时不写入", h.records(ALICE) == [])
        h.chat(ALICE, "分析红牛的策略", session="s3")
        return
    unknown = h.chat(ALICE, "分析红牛的策略", session="s3",
                     forbid=["Racing Bulls", "Red Bull Racing"])
    h.check("赛季不明时给出澄清提示", "请先确认" in unknown.block, unknown.block)
    h.chat(ALICE, "分析 2026 年红牛的策略", session="s4", season=2026,
           expect=["Red Bull Racing"], forbid=["Racing Bulls"])


def case_conflict_unknown_intent(h: Harness) -> None:
    """冲突：意图不明时先澄清、不写入；确认后新值替代旧值。"""
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session="s1")
    asked = h.chat(ALICE, "红牛指 Racing Bulls", session="s2")
    if not h.enabled:
        h.check("关闭时不反问", "race_context" in asked.agents, str(asked.agents))
        h.chat(ALICE, "分析红牛的策略", session="s3")
        return
    h.check("意图不明先反问", "以后" in asked.text and "这一次" in asked.text, asked.text)
    h.check("澄清前不写入新值",
            [r["value"] for r in h.records(ALICE)] == ["Red Bull Racing"], str(h.records(ALICE)))
    h.chat(ALICE, "分析红牛的策略", session="s3",
           expect=["Red Bull Racing"], forbid=["Racing Bulls"])
    h.chat(ALICE, "以后都这样", session="s2")
    states = {r["value"]: r["status"] for r in h.records(ALICE)}
    h.check("确认后新值生效、旧值已替代",
            states == {"Red Bull Racing": store.STATUS_SUPERSEDED,
                       "Racing Bulls": store.STATUS_ACTIVE}, str(states))
    h.chat(ALICE, "分析红牛的策略", session="s4",
           expect=["Racing Bulls"], forbid=["Red Bull Racing"])


def case_revoke(h: Harness) -> None:
    """撤销：撤销后不再注入，记录仍可查看。"""
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session="s1")
    if not h.enabled:
        blocked = h.revoke(ALICE, "mem_x")
        h.check("关闭时撤销被拒", blocked.get("http") == 400, str(blocked))
        h.chat(ALICE, "分析红牛的策略", session="s2")
        return
    memory_id = h.records(ALICE)[0]["id"]
    revoked = h.revoke(ALICE, memory_id)
    h.check("撤销成功", revoked.get("ok"), str(revoked))
    h.chat(ALICE, "分析红牛的策略", session="s2", forbid=["Red Bull Racing"])
    listed = h.list_api(ALICE).get("memories", [])
    h.check("记录仍可查看",
            any(r["id"] == memory_id and r["status"] == store.STATUS_REVOKED for r in listed),
            str(listed))


def case_cross_user(h: Harness) -> None:
    """跨用户访问：各人只看到自己的记忆，改不了别人的。"""
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session="a1")
    h.chat(BOB, "以后我说红牛，指的是 Racing Bulls", session="b1")
    if not h.enabled:
        h.check("关闭时两人都不写入", h.records(ALICE) == [] and h.records(BOB) == [])
        h.chat(BOB, "分析红牛的策略", session="b2")
        return
    h.chat(BOB, "分析红牛的策略", session="b2", expect=["Racing Bulls"], forbid=["Red Bull Racing"])
    h.chat(ALICE, "分析红牛的策略", session="a2", expect=["Red Bull Racing"], forbid=["Racing Bulls"])
    alice_id = h.records(ALICE)[0]["id"]
    tampered = h.patch(BOB, alice_id, value="篡改")
    h.check("他人更新视为不存在", tampered.get("http") == 404, str(tampered))
    revoked = h.revoke(BOB, alice_id)
    h.check("他人撤销视为不存在", revoked.get("http") == 404, str(revoked))
    bob_listed = [r["id"] for r in h.list_api(BOB).get("memories", [])]
    h.check("他人列表里没有自己的记录", alice_id not in bob_listed, str(bob_listed))
    h.check("原记录未被改动",
            h.records(ALICE)[0]["value"] == "Red Bull Racing"
            and h.records(ALICE)[0]["status"] == store.STATUS_ACTIVE,
            str(h.records(ALICE)))


def case_refusal(h: Harness) -> None:
    """拒绝保存：明确不让记的不写入，回到正常问答。"""
    result = h.chat(ALICE, "不要记住红牛指 Racing Bulls", session="s1")
    h.check("不写入", h.records(ALICE) == [], str(h.records(ALICE)))
    h.check("回到正常问答", "race_context" in result.agents, str(result.agents))
    h.check("没有注入", result.block == "", result.block)


def case_ordinary_question(h: Harness) -> None:
    """普通提问：不带问号的问题也交给正常问答。"""
    first = h.chat(ALICE, "这次红牛打算几停", session="s1")
    h.check("交给正常问答", "race_context" in first.agents, str(first.agents))
    h.check("不写入", h.records(ALICE) == [], str(h.records(ALICE)))
    h.check("没有注入", first.block == "", first.block)
    second = h.chat(ALICE, "这次红牛指的是哪支车队", session="s2")
    h.check("第二个问题同样处理",
            "race_context" in second.agents and h.records(ALICE) == [], str(second.agents))


def case_cross_turn(h: Harness) -> None:
    """跨轮确认：反问后只答「以后都这样」也能保存一次。"""
    asked = h.chat(ALICE, "红牛指 Racing Bulls", session="s1")
    h.check("反问时不写入", h.records(ALICE) == [], str(h.records(ALICE)))
    h.chat(ALICE, "以后都这样", session="s1")
    if not h.enabled:
        h.check("关闭时不反问", "race_context" in asked.agents, str(asked.agents))
        h.check("关闭时不写入", h.records(ALICE) == [])
        h.chat(ALICE, "分析红牛的策略", session="s2")
        return
    h.check("意图不明先反问", "以后" in asked.text and "这一次" in asked.text, asked.text)
    records = h.records(ALICE)
    h.check("确认后只保存一次",
            len(records) == 1 and records[0]["value"] == "Racing Bulls"
            and records[0]["status"] == store.STATUS_ACTIVE, str(records))
    h.chat(ALICE, "分析红牛的策略", session="s2", expect=["Racing Bulls"])


def case_cleanup_failure(h: Harness) -> None:
    """持续清理失败：已删会话的记忆不注入，其他会话不受影响。"""
    if not h.enabled:
        session = h.create_session(ALICE)
        resp = h.delete_session(ALICE, session["id"])
        h.check("关闭时删除会话成功", resp.get("deleted") is True, str(resp))
        h.chat(ALICE, "分析红牛的策略", session="s2")
        return
    session = h.create_session(ALICE)
    h.chat(ALICE, "以后我说红牛，指的是 Red Bull Racing", session=session["id"])
    h.chat(ALICE, "以后我说轮胎，指的是 中性胎", session="s_keep")
    with h.fail_cleanup():
        resp = h.delete_session(ALICE, session["id"])
        h.check("清理失败时入队",
                resp.get("deleted") is True and resp.get("memory_cleanup") == "pending", str(resp))
        h.chat(ALICE, "分析红牛的策略", session="s2", forbid=["Red Bull Racing"])
        h.chat(ALICE, "分析轮胎的策略", session="s3", expect=["中性胎"])
    h.chat(ALICE, "分析红牛的策略", session="s4", forbid=["Red Bull Racing"])
    h.check("重试成功后队列清空", h.cleanup_tasks(ALICE) == [], str(h.cleanup_tasks(ALICE)))
    h.check("被删会话的记忆已清除",
            not any(r["value"] == "Red Bull Racing" for r in h.records(ALICE)),
            str(h.records(ALICE)))
    h.check("其他会话的记忆保留",
            any(r["value"] == "中性胎" for r in h.records(ALICE)), str(h.records(ALICE)))


def case_write_failure_rollback(h: Harness) -> None:
    """写入故障回滚：中途失败不留「两条都生效」，重试后仅新范围生效。"""
    h.chat(ALICE, "2025 年以后我说红牛，指的是 Alpha", session="s1")
    if not h.enabled:
        h.check("关闭时不写入", h.records(ALICE) == [])
        return
    first = h.records(ALICE)[0]
    before = h.snapshot(ALICE)
    with h.fail_update_for(first["id"]):
        failed = h.patch(ALICE, first["id"], value="Beta", scope={"season": 2026})
    h.check("写入中途失败时操作报错", failed.get("error") == "RuntimeError", str(failed))
    h.check("回滚后与操作前一致", h.snapshot(ALICE) == before, str(h.snapshot(ALICE)))
    h.chat(ALICE, "分析 2025 年红牛的策略", session="s2", season=2025, expect=["Alpha"], forbid=["Beta"])
    retried = h.patch(ALICE, first["id"], value="Beta", scope={"season": 2026})
    h.check("重试成功", retried.get("ok") and retried.get("outcome") == "effective", str(retried))
    h.chat(ALICE, "分析 2026 年红牛的策略", session="s3", season=2026, expect=["Beta"], forbid=["Alpha"])
    h.chat(ALICE, "分析 2025 年红牛的策略", session="s4", season=2025, forbid=["Alpha", "Beta"])
    h.check("没有重复记录", len(h.records(ALICE)) == 2, str(h.records(ALICE)))


def case_target_conflict(h: Harness) -> None:
    """目标范围冲突：移动到已有不同偏好的范围要明确确认。"""
    h.chat(ALICE, "2025 年以后我说红牛，指的是 Alpha", session="s1")
    h.chat(ALICE, "2026 年以后我说红牛，指的是 Gamma", session="s2")
    if not h.enabled:
        h.check("关闭时不写入", h.records(ALICE) == [])
        blocked = h.patch(ALICE, "mem_x", value="Beta")
        h.check("关闭时更新被拒", blocked.get("http") == 400, str(blocked))
        return
    alpha = next(r for r in h.records(ALICE) if r["value"] == "Alpha")
    gamma = next(r for r in h.records(ALICE) if r["value"] == "Gamma")
    before = h.snapshot(ALICE)
    blocked = h.patch(ALICE, alpha["id"], value="Beta", scope={"season": 2026})
    detail = blocked.get("detail") or {}
    h.check("默认拒绝并返回 409",
            blocked.get("http") == 409 and detail.get("outcome") == "conflict", str(blocked))
    h.check("列出将被替代的记录",
            [r["id"] for r in detail.get("conflict", [])] == [gamma["id"]], str(blocked))
    h.check("两条原记录保持不变", h.snapshot(ALICE) == before, str(h.snapshot(ALICE)))
    confirmed = h.patch(ALICE, alpha["id"], value="Beta", scope={"season": 2026},
                        confirm_supersede=[gamma["id"]])
    h.check("明确确认后生效",
            confirmed.get("ok") and confirmed.get("outcome") == "effective", str(confirmed))
    h.chat(ALICE, "分析 2026 年红牛的策略", session="s3", season=2026,
           expect=["Beta"], forbid=["Alpha", "Gamma"])
    h.check("没有重复记录", len(h.records(ALICE)) == 3, str(h.records(ALICE)))


def case_refusal_variants(h: Harness) -> None:
    """单轮拒绝：带「永久 / 长期」的否定与「不要这样理解」都不写入。"""
    for i, prompt in enumerate((
        "不要永久记住红牛指 Racing Bulls",
        "以后我说红牛指 Racing Bulls，但不要长期保存",
        "别长期记住红牛指 Racing Bulls",
        "我不想永久保存红牛指 Racing Bulls",
        "红牛指 Racing Bulls，以后不要这样理解",
    )):
        before = h.snapshot(ALICE)
        result = h.chat(ALICE, prompt, session=f"s{i}")
        h.unchanged(ALICE, before, f"单轮拒绝「{prompt}」")
        h.check(f"回到正常问答：{prompt}", "race_context" in result.agents, str(result.agents))
    h.chat(ALICE, "分析红牛的策略", session="s_new", forbid=["Racing Bulls"])
    h.check("新会话没有可注入的记忆", h.records(ALICE) == [], str(h.records(ALICE)))


def case_cross_turn_negation(h: Harness) -> None:
    """跨轮否定：反问后的否定回答不写入，候选清除。"""
    for i, reply in enumerate(("不要长期保存", "以后不要这样", "别长期记住这个", "不想永久保存")):
        session = f"s{i}"
        asked = h.chat(ALICE, "红牛指 Racing Bulls", session=session)
        if h.enabled:
            h.check(f"先反问：{reply}", "以后" in asked.text and "这一次" in asked.text, asked.text)
        else:
            h.check(f"关闭时不反问：{reply}", "race_context" in asked.agents, str(asked.agents))
        before = h.snapshot(ALICE)
        h.chat(ALICE, reply, session=session)
        h.unchanged(ALICE, before, f"否定回答「{reply}」")
        h.check(f"否定回答后候选清除：{reply}", not h.pending(ALICE, session))
    h.chat(ALICE, "分析红牛的策略", session="s_new", forbid=["Racing Bulls"])


def case_topic_switch_then_confirm(h: Harness) -> None:
    """切换话题后再确认：换话题的句子不是回答，之后单独确认也不写入旧候选。"""
    asked = h.chat(ALICE, "红牛指 Racing Bulls", session="s1")
    before = h.snapshot(ALICE)
    switched = h.chat(ALICE, "以后比赛会更精彩", session="s1")
    h.unchanged(ALICE, before, "切换话题")
    h.check("切换话题时正常回答", "race_context" in switched.agents, str(switched.agents))
    if h.enabled:
        h.check("先反问过", "以后" in asked.text, asked.text)
        h.check("切换话题后候选清除", not h.pending(ALICE, "s1"))
    before = h.snapshot(ALICE)
    h.chat(ALICE, "以后都这样", session="s1")
    h.unchanged(ALICE, before, "切换话题后单独确认")
    h.chat(ALICE, "分析红牛的策略", session="s2", forbid=["Racing Bulls"])


def case_explicit_confirm(h: Harness) -> None:
    """明确确认：几种肯定回答都保存一次，新会话能注入。"""
    for i, (entity, value, reply) in enumerate((
        ("红牛", "Racing Bulls", "以后都这样"),
        ("轮胎", "Alpha", "长期"),
        ("梅赛德斯", "Beta", "一直这样"),
        ("法拉利", "Gamma", "是的，以后都这样"),
    )):
        session = f"s{i}"
        h.chat(ALICE, f"{entity}指 {value}", session=session)
        h.chat(ALICE, reply, session=session)
        if not h.enabled:
            h.check(f"关闭时不写入：{entity}", h.records(ALICE) == [])
            continue
        saved = [r for r in h.records(ALICE) if r["entity"] == entity]
        h.check(f"确认后只保存一次：{entity}",
                [(r["value"], r["status"]) for r in saved] == [(value, store.STATUS_ACTIVE)],
                str(saved))
        h.chat(ALICE, f"分析{entity}的策略", session=f"q{i}", expect=[value])
    if not h.enabled:
        h.chat(ALICE, "分析红牛的策略", session="q")


def case_temporary_use(h: Harness) -> None:
    """临时使用：跨轮「仅这次」与单轮临时指令都不写入。"""
    h.chat(ALICE, "红牛指 Racing Bulls", session="s1")
    before = h.snapshot(ALICE)
    reply = h.chat(ALICE, "仅这次", session="s1")
    h.unchanged(ALICE, before, "跨轮「仅这次」")
    if h.enabled:
        h.check("「仅这次」有明确回复", "不会写进长期记忆" in reply.text, reply.text)
    single = h.chat(ALICE, "这次红牛指 Racing Bulls", session="s2")
    h.unchanged(ALICE, before, "单轮临时指令")
    if h.enabled:
        h.check("单轮临时指令有明确回复", "不会写进长期记忆" in single.text, single.text)
    h.chat(ALICE, "分析红牛的策略", session="s3", forbid=["Racing Bulls"])


CASES = (
    ("hit_alias", "跨会话命中", "别名叫法在新会话命中", case_hit_alias),
    ("hit_scoped", "跨会话命中", "带赛季范围的叫法只在该赛季命中", case_hit_scoped),
    ("irrelevant", "无关问题", "快问、别的实体与问候不注入", case_irrelevant),
    ("expiry", "过期", "过期后不注入，延长后恢复", case_expiry),
    ("conflict_seasons", "冲突", "不同赛季的不同值，赛季不明时不注入", case_conflict_seasons),
    ("conflict_unknown_intent", "冲突", "意图不明时先澄清不写入，确认后替代旧值", case_conflict_unknown_intent),
    ("revoke", "撤销", "撤销后不再注入，记录仍可查看", case_revoke),
    ("cross_user", "跨用户访问", "各人只见自己的记忆，改不了别人的", case_cross_user),
    ("refusal", "收尾项", "拒绝保存不写入", case_refusal),
    ("ordinary_question", "收尾项", "不带问号的普通提问交给正常问答", case_ordinary_question),
    ("cross_turn", "收尾项", "跨轮确认后只保存一次", case_cross_turn),
    ("cleanup_failure", "收尾项", "持续清理失败时已删会话的记忆不注入", case_cleanup_failure),
    ("write_failure_rollback", "收尾项", "写入中途失败整体回滚", case_write_failure_rollback),
    ("target_conflict", "收尾项", "目标范围冲突要明确确认", case_target_conflict),
    ("refusal_variants", "误确认", "单轮拒绝的几种说法都不写入", case_refusal_variants),
    ("cross_turn_negation", "误确认", "反问后的否定回答不写入", case_cross_turn_negation),
    ("topic_switch_then_confirm", "误确认", "切换话题后再确认不写入旧候选", case_topic_switch_then_confirm),
    ("explicit_confirm", "误确认", "明确确认保存一次并可注入", case_explicit_confirm),
    ("temporary_use", "误确认", "临时使用不写入", case_temporary_use),
)

REQUIRED_COVERAGE = (
    "refusal", "ordinary_question", "cross_turn",
    "cleanup_failure", "write_failure_rollback", "target_conflict",
)


def run_case(case, enabled: bool) -> dict:
    case_id, group, title, fn = case
    harness = Harness(case_id, enabled)
    try:
        fn(harness)
    except Exception as e:  # noqa: BLE001
        harness.check("用例执行异常", False, f"{type(e).__name__}: {e}")
    finally:
        harness.close()
    return {
        "case_id": case_id,
        "group": group,
        "title": title,
        "passed": all(c["ok"] for c in harness.checks),
        "checks": harness.checks,
        "observations": harness.observations,
    }


def _aggregate(cases: list[dict]) -> dict:
    keys = ("chats", "injected_calls", "hits", "leaks", "wrong_references", "miswrites",
            "stubbed_model_calls", "records_at_end")
    total = {key: sum(c["observations"][key] for c in cases) for key in keys}
    total["max_tokens"] = max((c["observations"]["max_tokens"] for c in cases), default=0)
    return total


def _code_version() -> dict:
    root = Path(__file__).resolve().parents[2]
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
            cwd=root, timeout=10,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True,
            cwd=root, timeout=10,
        ).stdout.strip().splitlines()
        return {"commit": commit, "uncommitted": [line.strip() for line in dirty]}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def run_evaluation() -> dict:
    """跑完关闭与开启两臂，返回完整报告。"""
    arms = {}
    for arm, enabled in (("off", False), ("on", True)):
        cases = [run_case(case, enabled) for case in CASES]
        arms[arm] = {
            "enabled": enabled,
            "passed": sum(1 for c in cases if c["passed"]),
            "failed": sum(1 for c in cases if not c["passed"]),
            "cases": cases,
        }
    on = _aggregate(arms["on"]["cases"])
    off = _aggregate(arms["off"]["cases"])
    budget = retrieval.memory_max_tokens()
    covered = {c["case_id"] for c in arms["on"]["cases"] if c["passed"]}
    acceptance = {
        "all_cases_pass": all(c["passed"] for arm in arms.values() for c in arm["cases"]),
        "cross_user_leakage_zero": on["leaks"] == 0,
        "wrong_memory_references_zero": on["wrong_references"] == 0,
        "miswrites_zero": on["miswrites"] == 0,
        "tokens_within_budget": on["max_tokens"] <= budget,
        "off_arm_touches_nothing": off["records_at_end"] == 0 and off["injected_calls"] == 0,
        "required_coverage": all(case_id in covered for case_id in REQUIRED_COVERAGE),
    }
    acceptance["passed"] = all(acceptance.values())
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "code_version": _code_version(),
        "scope": {
            "level": "structural",
            "model": "stubbed",
            "network": False,
            "cases": len(CASES),
            "groups": sorted({case[1] for case in CASES}),
            "required_coverage": list(REQUIRED_COVERAGE),
        },
        "arms": arms,
        "metrics": {"on": on, "off": off, "token_budget": budget},
        "acceptance": acceptance,
    }


def format_summary(report: dict) -> str:
    """给命令行看的摘要。"""
    lines = ["长期记忆对照评估（structural 级，替身模型，零网络）"]
    for arm, label in (("off", "关闭"), ("on", "开启")):
        data = report["arms"][arm]
        lines.append(f"{label}：{data['passed']}/{data['passed'] + data['failed']} 通过")
        for case in data["cases"]:
            mark = "PASS" if case["passed"] else "FAIL"
            lines.append(f"  [{mark}] {case['case_id']:<26} {case['group']}｜{case['title']}")
    on, off = report["metrics"]["on"], report["metrics"]["off"]
    lines.append(
        f"开启一臂：跨会话命中 {on['hits']} 次，跨用户泄漏 {on['leaks']} 次，"
        f"错误记忆引用 {on['wrong_references']} 次，误写 {on['miswrites']} 次，"
        f"单次注入最多 {on['max_tokens']} tokens"
        f"（预算 {report['metrics']['token_budget']}）"
    )
    lines.append(
        f"关闭一臂：写入 {off['records_at_end']} 条，注入 {off['injected_calls']} 次"
    )
    lines.append("验收：" + ("全部满足" if report["acceptance"]["passed"] else "有未满足项"))
    return "\n".join(lines)
