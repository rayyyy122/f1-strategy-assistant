"""长期记忆的用户控制（Phase 1 / M1-4）：查看、更新、撤销，以及删除来源会话时清理。

三条硬规则：
- 所有操作都按归属过滤；别人的记忆一律当作不存在，不泄露存在性；
- 开关关闭时不读也不写；
- 每次变更都返回结构化结果（做了什么、影响哪些记录、原因），并写日志。

「更新」复用写入校验：偏好按用户明确永久修改处理（新值生效、旧值失效）；
事实仍需可核验的证据，核验失败则拒绝新值并保留旧值。值与适用范围都没变时只改
有效期，不进写入校验（M1-4d）。

更新结果按数据库里的实际状态区分（M1-4b）：已生效 / 待核 / 未变化 / 拒绝，
另有「仅有效期更新」；`affected` 只列真正发生变化的记录，与数据库和日志一致。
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
OUTCOME_METADATA = "metadata_updated"  # 只改了有效期，值与适用范围不变（M1-4d）
OUTCOME_CONFLICT = "conflict"       # 目标范围已有不同偏好，需要用户明确确认（M1-4k）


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
    outcome: str = ""                # update：effective / pending / unchanged / rejected / conflict
    conflict: list[dict] | None = None  # 会被替代、需要用户确认的记录（outcome=conflict）

    def to_dict(self) -> dict:
        return asdict(self)


def _disabled(action: str, memory_id: str | None = None) -> ControlResult:
    return ControlResult(False, action, "长期记忆开关已关闭（不读也不写）",
                         memory_id=memory_id, outcome=OUTCOME_REJECTED)


def _not_found(action: str, memory_id: str) -> ControlResult:
    return ControlResult(False, action, "未找到这条记忆", memory_id=memory_id,
                         not_found=True, outcome=OUTCOME_REJECTED)


def _rejected(memory_id: str, reason: str) -> ControlResult:
    return ControlResult(False, "update", reason, memory_id=memory_id, outcome=OUTCOME_REJECTED)


class _AbortUpdate(Exception):
    """写入阶段主动放弃：让事务回滚，再把原因返回给调用方。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _AbortConflict(Exception):
    """目标范围已有不同偏好：让事务回滚，把会被替代的记录交还给调用方（M1-4k）。"""

    def __init__(self, records: list[dict], stale: bool):
        super().__init__("conflict")
        self.records = records
        self.stale = stale  # 用户确认过的记录与现在会被替代的记录对不上


def _would_supersede(target, kind, entity, attribute, value, scope, records) -> list[dict]:
    """按写入校验的口径，找出这次更新会替代的、目标记录以外的记录（M1-4k）。"""
    attribute_key = guard.canonical_attribute(kind, attribute)
    victims: list[dict] = []
    for record in records:
        if record["id"] == target["id"]:
            continue
        if record["status"] in (store.STATUS_REVOKED, store.STATUS_SUPERSEDED):
            continue
        if record["kind"] != kind or _norm(record["entity"]) != _norm(entity):
            continue
        if guard.canonical_attribute(record["kind"], record["attribute"]) != attribute_key:
            continue
        if not guard.scopes_overlap(record.get("scope") or {}, scope):
            continue
        if _norm(record["value"]) == _norm(value):
            continue
        victims.append(record)
    return victims


def _target_changed(fresh: dict, target: dict) -> bool:
    """事务里复核目标：与事务外读到的快照相比，值、范围、状态、有效期或属性变了就算被改动。"""
    return (
        _norm(fresh["value"]) != _norm(target["value"])
        or _scope_key(fresh.get("scope")) != _scope_key(target.get("scope"))
        or fresh["status"] != target["status"]
        or not _same_expiry(fresh.get("expires_at"), target.get("expires_at"))
        or fresh["attribute"] != target["attribute"]
        or fresh["kind"] != target["kind"]
    )


def _norm(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _scope_key(scope) -> tuple:
    return tuple(sorted((str(k).strip(), str(v).strip()) for k, v in (scope or {}).items()))


def _same_expiry(a, b) -> bool:
    """两个有效期是否同一时刻（都为空算相同）。"""
    a_text = (a or "").strip() or None
    b_text = (b or "").strip() or None
    if a_text is None or b_text is None:
        return a_text == b_text
    a_dt, b_dt = store.parse_instant(a_text), store.parse_instant(b_text)
    if a_dt is None or b_dt is None:
        return a_text == b_text
    return a_dt == b_dt


def _expiry_action(old, new) -> str:
    """有效期是新增、延长、缩短还是清除。"""
    old_dt, new_dt = store.parse_instant(old), store.parse_instant(new)
    if old_dt is None:
        return "新增"
    if new_dt is None:
        return "清除"
    return "延长" if new_dt > old_dt else "缩短"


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
    value: str | None = None,
    *,
    scope: dict | None = None,
    expires_at: str | None = None,
    utterance: str | None = None,
    confirm_supersede: list[str] | None = None,
    now: datetime | None = None,
) -> ControlResult:
    """更新一条记忆。

    value、scope、expires_at 为 None 表示不改；expires_at 传空串表示清除有效期。
    值或适用范围变了就走写入校验（偏好按用户明确永久修改处理，事实由服务端核验，
    核验失败则拒绝新值并保留旧值）；都没变时只改有效期，不进写入校验，也不会
    顺带确认待核记录（M1-4d）。

    改适用范围按「移动」处理（M1-4e）：PATCH 改的是这条记录本身，改完原记录标记为
    已替代、旧范围不再生效；值变了而范围没变（或新旧范围重叠）时，原记录的去留仍由
    写入校验决定。

    目标范围已有不同偏好时默认拒绝移动（M1-4k）：返回 conflict 与会被替代的记录，
    两条原记录保持不变；confirm_supersede 带上这些记录的 id 才继续，且必须与当时
    会被替代的记录完全一致，否则按过期确认处理。

    写入阶段（目标复核、写入校验、旧记录失效）在同一个事务里，任何一步失败都整体
    回滚（M1-4j）。

    返回的 outcome 按数据库里的实际状态给出（M1-4b），不看「是不是同一条 ID」。
    """
    if not long_term_memory_enabled():
        return _disabled("update", memory_id)
    if expires_at is not None:
        # 无效时间在提交前拒绝：不调工具、不写库，原记录与其他记忆照常可用
        try:
            store.validate_expires_at(expires_at)
        except ValueError as e:
            return ControlResult(False, "update", str(e), memory_id=memory_id,
                                 outcome=OUTCOME_REJECTED)
        expires_at = expires_at.strip()
    if scope is not None and not isinstance(scope, dict):
        return ControlResult(False, "update", "适用范围必须是对象", memory_id=memory_id,
                             outcome=OUTCOME_REJECTED)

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

    wanted_value = target["value"] if value is None else value
    wanted_scope = dict(target.get("scope") or {}) if scope is None else dict(scope)
    wanted_expires = target.get("expires_at") if expires_at is None else (expires_at or None)
    scope_changed = _scope_key(wanted_scope) != _scope_key(target.get("scope"))
    content_changed = _norm(wanted_value) != _norm(target["value"]) or scope_changed
    confirmed = None if confirm_supersede is None else {str(i) for i in confirm_supersede}

    # 值与适用范围都没变：只处理有效期。待核记录只有明确给出值时才走写入校验（确认）。
    if not content_changed and (value is None or target["status"] == store.STATUS_ACTIVE):
        return _update_expiry_only(owner_id, memory_id, target, expires_at, now=now)

    entity, attribute = target["entity"], target["attribute"]
    said = utterance or f"用户更新：{entity} 的 {attribute} 改为 {wanted_value}"
    # 提交前校验：能在写入校验之前拒绝的，就不要先调工具或动记录
    if len(str(wanted_value).strip()) > store.MAX_VALUE_LEN:
        return _rejected(memory_id, f"值超过 {store.MAX_VALUE_LEN} 字上限")
    if len(said.strip()) > store.MAX_UTTERANCE_LEN:
        return _rejected(memory_id, f"说明超过 {store.MAX_UTTERANCE_LEN} 字上限")
    injection = guard.check_injection(entity, attribute, wanted_value, said)
    if injection:
        return _rejected(memory_id, injection)

    evidence = evidence_check = None
    if target["kind"] == store.KIND_FACT:
        verified, reason = await fact_verifier.verify(entity, attribute, wanted_value, wanted_scope)
        if verified is None:
            return _rejected(memory_id, f"事实核验未通过：{reason}")
        entity, attribute, wanted_value = verified.entity, verified.attribute, verified.value
        wanted_scope = verified.scope
        evidence, evidence_check = verified.evidence, verified.evidence_check

    # 「移动」语义（M1-4e）：PATCH 改的是这条记录本身，改完旧范围不再生效。
    #   - 新旧范围不重叠：原记录本来就不参与这次冲突比较，写入后由本次更新把它标记为已替代；
    #   - 值没变、只是范围变了且新旧范围重叠：写入校验会命中同值的原记录并原样返回，
    #     所以先把它移出比较，让新范围落到新记录上；
    #   - 值变了且范围重叠：原记录是真正的冲突候选，去留由写入校验决定
    #     （事实证据相互矛盾时新旧都待核），不额外移动。
    overlap = guard.scopes_overlap(target.get("scope") or {}, wanted_scope)
    value_same = _norm(wanted_value) == _norm(target["value"])
    moves_target = content_changed and (value_same or not overlap)
    detach_first = content_changed and value_same and overlap

    # 写入阶段放进同一个事务（M1-4j）：目标复核、移出比较、写入校验（含其内部对同值与
    # 冲突记录的状态更新）、旧记录失效、有效期补写。事实核验要调工具，留在事务之外。
    try:
        with store.transaction() as conn:
            fresh = store.get_memory(memory_id, owner_id, include_expired=True, now=now, conn=conn)
            if fresh is None or _target_changed(fresh, target):
                raise _AbortUpdate("这条记忆刚被其他操作改动，请重试")

            if scope_changed:
                # 移动到已有不同偏好的范围：默认拒绝，等用户明确确认（M1-4k）
                victims = _would_supersede(
                    target, target["kind"], entity, attribute, wanted_value, wanted_scope,
                    store.list_memories(owner_id, now=now, conn=conn),
                )
                if victims and (confirmed is None or confirmed != {r["id"] for r in victims}):
                    raise _AbortConflict(victims, confirmed is not None)

            if detach_first:
                store.update_memory(memory_id, owner_id, status=store.STATUS_SUPERSEDED,
                                    conflict_with=[], now=now, conn=conn)

            decision = guard.submit_correction(
                owner_id,
                entity,
                attribute,
                wanted_value,
                said,
                source=store.SOURCE_USER_EXPLICIT,
                kind=target["kind"],
                scope=wanted_scope,
                update_intent=guard.UPDATE_INTENT_PERMANENT,
                evidence=evidence,
                evidence_check=evidence_check,
                source_session_id=target.get("source_session_id"),
                expires_at=wanted_expires,
                now=now,
                conn=conn,
            )
            if decision.rejected:
                raise _AbortUpdate(decision.reason)

            new_id = decision.record["id"] if decision.record else None
            if moves_target and new_id and new_id != memory_id:
                store.update_memory(memory_id, owner_id, status=store.STATUS_SUPERSEDED,
                                    superseded_by=new_id, conflict_with=[], now=now, conn=conn)

            # 写入校验命中已有记录时不会带上有效期：按请求补上
            if (new_id and expires_at is not None
                    and not _same_expiry(decision.record.get("expires_at"), wanted_expires)):
                store.update_memory(new_id, owner_id, expires_at=expires_at, now=now, conn=conn)
    except _AbortConflict as conflict:
        reason = ("将被替代的记录有变化，请重新确认" if conflict.stale
                  else "目标范围已有不同的偏好，确认后才会替代它们")
        return ControlResult(False, "update", reason, memory_id=memory_id,
                             outcome=OUTCOME_CONFLICT, conflict=conflict.records)
    except _AbortUpdate as abort:
        return _rejected(memory_id, abort.reason)

    return _result_from_state(owner_id, memory_id, decision, before,
                              content_changed=content_changed, moved=moves_target, now=now)


def _update_expiry_only(owner_id, memory_id, target, expires_at, *,
                        now: datetime | None = None) -> ControlResult:
    """值与适用范围都没变：只处理有效期（M1-4d）。"""
    if _same_expiry(target.get("expires_at"), expires_at):
        result = ControlResult(True, "update", "值、适用范围与有效期均未变化，无需更新",
                               memory_id=memory_id, record=target, outcome=OUTCOME_UNCHANGED)
    else:
        action = _expiry_action(target.get("expires_at"), expires_at)
        updated = store.update_memory(memory_id, owner_id, expires_at=expires_at, now=now)
        result = ControlResult(True, "update", f"有效期已{action}，值与适用范围不变",
                               memory_id=memory_id, affected=[memory_id], record=updated,
                               outcome=OUTCOME_METADATA)
    logger.info(
        f"长期记忆更新 owner={owner_id} {memory_id} -> {result.memory_id} "
        f"outcome={result.outcome} affected={result.affected}：{result.reason}"
    )
    return result


def _result_from_state(owner_id, memory_id, decision, before: dict, *,
                       content_changed: bool = True, moved: bool = False,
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
    elif not content_changed and before.get(new_id, {}).get("status") == record["status"]:
        # 值与适用范围都没变、状态也没变：只是有效期跟着请求改了
        outcome = OUTCOME_METADATA
        action = _expiry_action(before[new_id].get("expires_at"), record.get("expires_at"))
        reason = f"有效期已{action}，值与适用范围不变"
    elif record["status"] == store.STATUS_ACTIVE:
        outcome = OUTCOME_EFFECTIVE
        old = after.get(memory_id)
        old_superseded = old is not None and old["status"] == store.STATUS_SUPERSEDED
        if new_id == memory_id:
            reason = "已确认待核值：这条记忆转为生效"
            if decision.superseded:
                reason += "，其余冲突记录已标记为已替代"
        elif moved and old_superseded:
            reason = "修改已生效，原适用范围不再生效（旧记录已标记为已替代）"
        elif old_superseded:
            reason = "新值已生效，旧值失效"
        else:
            reason = "新值已生效"
        others = [i for i in decision.superseded if i != memory_id]
        if new_id != memory_id and others:
            reason += f"；另外替代了 {len(others)} 条冲突记录"
    else:
        outcome = OUTCOME_PENDING
        reason = decision.reason
        if moved:
            reason += "；原记录已标记为已替代，原适用范围不再生效"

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
