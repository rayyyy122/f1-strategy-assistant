"""长期记忆的用户控制（Phase 1 / M1-4）：查看、更新、撤销，以及删除来源会话时清理。

三条硬规则：
- 所有操作都按归属过滤；别人的记忆一律当作不存在，不泄露存在性；
- 开关关闭时不读也不写；
- 每次变更都返回结构化结果（做了什么、影响哪些记录、原因），并写日志。

「更新」复用写入校验：偏好按用户明确永久修改处理（新值生效、旧值失效）；
事实仍需可核验的证据，核验失败则拒绝新值并保留旧值。

更新结果按数据库里的实际状态区分（M1-4b）：已生效 / 待核 / 未变化 / 拒绝，
`affected` 只列真正发生变化的记录，与数据库和日志一致。
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime

from ..config import long_term_memory_enabled
from . import fact_verifier
from . import long_term_store as store
from . import write_guard as guard
from .long_term_store import MemoryDisabledError

logger = logging.getLogger(__name__)


# 更新结果按数据库里的实际状态区分（M1-4b）
OUTCOME_EFFECTIVE = "effective"     # 新值已生效
OUTCOME_PENDING = "pending"         # 新旧值待核，暂不注入
OUTCOME_UNCHANGED = "unchanged"     # 什么都没变
OUTCOME_REJECTED = "rejected"       # 拒绝，原记录不动


@dataclass
class ControlResult:
    """一次变更操作的结果。"""

    ok: bool
    action: str                      # view / update / revoke / cleanup
    reason: str = ""
    memory_id: str | None = None
    affected: list[str] = field(default_factory=list)   # 实际发生变化的记录 id
    record: dict | None = None
    not_found: bool = False          # 记录不存在或不属于该用户
    outcome: str = ""                # update：effective / pending / unchanged / rejected

    def to_dict(self) -> dict:
        return asdict(self)


def _disabled(action: str, memory_id: str | None = None) -> ControlResult:
    return ControlResult(False, action, "长期记忆开关已关闭（不读也不写）",
                         memory_id=memory_id, outcome=OUTCOME_REJECTED)


def _not_found(action: str, memory_id: str) -> ControlResult:
    return ControlResult(False, action, "未找到这条记忆", memory_id=memory_id,
                         not_found=True, outcome=OUTCOME_REJECTED)


def list_for_user(owner_id: str | None, *, now: datetime | None = None) -> list[dict]:
    """查看：列出本人的全部记忆（含待核、已替代、已撤销、已过期），供用户管理。

    恢复查看前先把排队中的清理任务跑完（M1-4c），用户看到的是清理后的状态。
    """
    if not long_term_memory_enabled():
        return []
    try:
        store.run_cleanup_tasks(owner_id, now=now)
        return store.list_memories(owner_id, include_expired=True, now=now)
    except MemoryDisabledError:
        return []  # 归属不明：个人记忆停用


def cleanup_status(owner_id: str | None) -> dict:
    """排队中的清理任务状态（M1-4c），供接口区分清理完成、待处理与失败。

    done：队列为空；pending：有任务还没试过；failed：有任务试过但失败（仍在队列里，会继续重试）。
    """
    try:
        tasks = store.list_cleanup_tasks(owner_id)
    except MemoryDisabledError:
        return {"status": store.CLEANUP_DONE, "pending_sessions": []}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取长期记忆清理队列失败：{e}")
        return {"status": store.CLEANUP_FAILED, "pending_sessions": []}
    status = store.CLEANUP_DONE
    if tasks:
        status = (store.CLEANUP_FAILED if any(t["attempts"] for t in tasks)
                  else store.CLEANUP_PENDING)
    return {"status": status, "pending_sessions": [t["session_id"] for t in tasks]}


async def update(
    owner_id: str | None,
    memory_id: str,
    value: str,
    *,
    scope: dict | None = None,
    expires_at: str | None = None,
    utterance: str | None = None,
    now: datetime | None = None,
) -> ControlResult:
    """更新：用户明确永久修改一条记忆，新值生效、旧值失效。

    走写入校验；比赛事实的证据由服务端自己查工具核验，客户端提交的证据一律不采信，
    核验失败时拒绝新值并保留旧值。

    返回的 outcome 按数据库里的实际状态给出（M1-4b），不看「是不是同一条 ID」。
    """
    if not long_term_memory_enabled():
        return _disabled("update", memory_id)

    try:
        before = {r["id"]: r for r in store.list_memories(owner_id, include_expired=True, now=now)}
    except MemoryDisabledError:
        return _not_found("update", memory_id)
    target = before.get(memory_id)
    if target is None:
        return _not_found("update", memory_id)
    if target["status"] == store.STATUS_REVOKED:
        return ControlResult(False, "update", "已撤销的记忆不能更新，请重新写入",
                             memory_id=memory_id, outcome=OUTCOME_REJECTED)
    if target["status"] == store.STATUS_SUPERSEDED:
        return ControlResult(False, "update", "这条记忆已被替代，请更新当前生效的那条",
                             memory_id=memory_id, outcome=OUTCOME_REJECTED)

    evidence = evidence_check = None
    entity, attribute = target["entity"], target["attribute"]
    wanted_scope = scope if scope is not None else (target.get("scope") or {})
    if target["kind"] == store.KIND_FACT:
        verified, reason = await fact_verifier.verify(entity, attribute, value, wanted_scope)
        if verified is None:
            return ControlResult(False, "update", f"事实核验未通过：{reason}",
                                 memory_id=memory_id, outcome=OUTCOME_REJECTED)
        entity, attribute, value = verified.entity, verified.attribute, verified.value
        wanted_scope = verified.scope
        evidence, evidence_check = verified.evidence, verified.evidence_check

    decision = guard.submit_correction(
        owner_id,
        entity,
        attribute,
        value,
        utterance or f"用户更新：{target['entity']} 的 {target['attribute']} 改为 {value}",
        source=store.SOURCE_USER_EXPLICIT,
        kind=target["kind"],
        scope=wanted_scope,
        update_intent=guard.UPDATE_INTENT_PERMANENT,
        evidence=evidence,
        evidence_check=evidence_check,
        source_session_id=target.get("source_session_id"),
        expires_at=expires_at if expires_at is not None else target.get("expires_at"),
        now=now,
    )
    if decision.rejected:
        return ControlResult(False, "update", decision.reason, memory_id=memory_id,
                             outcome=OUTCOME_REJECTED)

    return _result_from_state(owner_id, memory_id, decision, before, now=now)


def _result_from_state(owner_id, memory_id, decision, before: dict, *,
                       now: datetime | None = None) -> ControlResult:
    """按数据库里的实际变化给出更新结果（M1-4b）。

    不看「是不是同一条 ID」：同一 ID 从待核转为生效也是一次有效更新；新记录待核时
    不能说「新值已生效」。affected 只列真正发生变化的记录，与数据库一致。
    """
    after = {r["id"]: r for r in store.list_memories(owner_id, include_expired=True, now=now)}
    changed = [i for i, record in after.items() if before.get(i) != record]
    new_id = decision.record["id"] if decision.record else None
    record = after.get(new_id) if new_id else None
    affected = ([new_id] if new_id in changed else []) + [i for i in changed if i != new_id]

    if not changed or record is None:
        outcome = OUTCOME_UNCHANGED
        reason = ("值未变化，仍待核" if record and record["status"] == store.STATUS_PENDING
                  else "值未变化，无需更新")
    elif record["status"] == store.STATUS_ACTIVE:
        outcome = OUTCOME_EFFECTIVE
        old = after.get(memory_id)
        if new_id == memory_id:
            reason = "已确认待核值：这条记忆转为生效"
            if decision.superseded:
                reason += "，其余冲突记录已标记为已替代"
        elif old is not None and old["status"] == store.STATUS_SUPERSEDED:
            reason = "新值已生效，旧值失效"
        else:
            reason = "新值已生效"
    else:
        outcome = OUTCOME_PENDING
        reason = decision.reason

    result = ControlResult(True, "update", reason, memory_id=new_id, affected=affected,
                           record=record, outcome=outcome)
    logger.info(
        f"长期记忆更新 owner={owner_id} {memory_id} -> {result.memory_id} "
        f"outcome={result.outcome} affected={result.affected}：{result.reason}"
    )
    return result


def revoke(owner_id: str | None, memory_id: str, *, now: datetime | None = None) -> ControlResult:
    """撤销：标记为已撤销，之后不再注入；长期记录保留以便查看。"""
    if not long_term_memory_enabled():
        return _disabled("revoke", memory_id)

    try:
        target = store.get_memory(memory_id, owner_id, include_expired=True, now=now)
    except MemoryDisabledError:
        return ControlResult(False, "revoke", "未找到这条记忆", memory_id=memory_id, not_found=True)
    if target is None:
        return ControlResult(False, "revoke", "未找到这条记忆", memory_id=memory_id, not_found=True)
    if target["status"] == store.STATUS_REVOKED:
        return ControlResult(True, "revoke", "已经是撤销状态", memory_id=memory_id,
                             affected=[], record=target)

    updated = store.update_memory(
        memory_id, owner_id, status=store.STATUS_REVOKED, conflict_with=[], now=now,
    )
    result = ControlResult(True, "revoke", "已撤销，不再注入", memory_id=memory_id,
                           affected=[memory_id], record=updated)
    logger.info(f"长期记忆撤销 owner={owner_id} {memory_id}")
    return result


def cleanup_session(owner_id: str | None, session_id: str, *,
                    now: datetime | None = None) -> ControlResult:
    """删除来源会话时清理关联记忆与引用：物理删除来源为该会话的本人记忆。

    不受长期记忆开关影响（M1-4c）：这是用户明确的删除请求，关闭开关时也必须履行。
    outcome：done 已清理 / pending 暂时清不了但已排队，恢复检索前重试 /
    failed 清理失败且没能排队（调用方应保留会话，让用户重试）。
    """
    if not (owner_id or "").strip():
        # 匿名请求只能删无归属会话，而无归属会话不会成为长期记忆的来源
        return ControlResult(True, "cleanup", "匿名会话不会产生长期记忆，无需清理",
                             outcome=store.CLEANUP_DONE)

    try:
        removed, fixed = store.delete_memories_by_session(owner_id, session_id, now=now)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"删除会话 {session_id} 时清理长期记忆失败：{e}")
        try:
            store.enqueue_cleanup_task(owner_id, session_id, error=str(e), now=now)
        except Exception as queue_error:  # noqa: BLE001
            logger.warning(f"清理任务排队失败：{queue_error}")
            return ControlResult(False, "cleanup", f"关联记忆清理失败：{e}",
                                 outcome=store.CLEANUP_FAILED)
        return ControlResult(True, "cleanup", "关联记忆暂时清理不了，已排队，恢复检索前会重试",
                             outcome=store.CLEANUP_PENDING)

    try:
        store.remove_cleanup_task(owner_id, session_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"清理完成后移除排队任务失败（下次重试会空跑一次）：{e}")

    detail = f"已清理 {len(removed)} 条关联记忆"
    if fixed:
        detail += f"，并清掉 {fixed} 条记录里的失效引用"
    result = ControlResult(True, "cleanup", detail, affected=removed, outcome=store.CLEANUP_DONE)
    logger.info(
        f"删除会话 {session_id} 后清理长期记忆 owner={owner_id}：{removed}（引用修正 {fixed} 条）"
    )
    return result
