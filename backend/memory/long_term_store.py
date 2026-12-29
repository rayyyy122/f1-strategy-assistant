"""长期记忆存储（Phase 1）——用户明确纠正的持久化，带归属隔离。

M1-1：存储与隔离。M1-2：种类（个人偏好 / 比赛事实）、状态（生效 / 待核 / 已替代 /
已撤销）、来源、用户原话、工具证据、属性、适用范围与冲突引用。内容校验、事实核验与
冲突判定在 write_guard 里；这里只守存储层不变量。

设计要点：
- 归属（owner_id）来自请求的 X-Client-Id。它是浏览器 localStorage 里的匿名 id，
  由客户端提供、没有鉴权：隔离能防「串号」，不能防伪造；换浏览器或清掉
  localStorage 就成了新用户，旧记忆取不回来。
- Phase 1 所有记忆都按 owner_id 隔离，已核验的比赛事实也不跨用户共享。
  以后若建公共事实库，只能由系统独立查权威数据源并核验后写入，且不得复制
  这里的 utterance（用户原话）、source_session_id（来源会话）与 owner_id。
- 归属无法确定（owner_id 为空）时，个人记忆整体停用：读、写、改、删全部拒绝，
  不设「匿名共享桶」，避免把不同人的纠正混在一起。
- 读、改、删一律按 (id, owner_id) 过滤；归属不符等同于不存在，不泄露存在性。
- 每条记录写入时间与有效期；过期记录默认不返回，也不物理删除（清理留到 M1-4）。
- 时间比较统一口径（M1-4a）：带时区的值按自带时区换算成 UTC，无时区的值按服务器
  本地时间解释；非法时间在提交前拒绝。
- 存储层拒绝非「用户明确纠正」的来源，也拒绝没有工具证据的比赛事实，
  避免以后有人绕过 write_guard 直接写库。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..config import DATABASE_PATH

DB_PATH: Path = DATABASE_PATH

MAX_ENTITY_LEN = 200
MAX_ATTRIBUTE_LEN = 100
MAX_VALUE_LEN = 1000
MAX_UTTERANCE_LEN = 2000

KIND_PREFERENCE = "preference"   # 个人偏好：只对本人有效
KIND_FACT = "fact"               # 比赛事实：必须有可核实的数据支持
KINDS = (KIND_PREFERENCE, KIND_FACT)

STATUS_ACTIVE = "active"         # 生效，可注入
STATUS_PENDING = "pending"       # 待核（冲突未解决），不注入
STATUS_SUPERSEDED = "superseded" # 已被新值替代，不注入
STATUS_REVOKED = "revoked"       # 已撤销，不注入
STATUSES = (STATUS_ACTIVE, STATUS_PENDING, STATUS_SUPERSEDED, STATUS_REVOKED)

SOURCE_USER_EXPLICIT = "user_explicit"
ALLOWED_SOURCES = (SOURCE_USER_EXPLICIT,)

# 删除来源会话时清理关联记忆的结果（M1-4c）
CLEANUP_DONE = "done"         # 已清理
CLEANUP_PENDING = "pending"   # 暂时清不了，已排队，恢复检索前重试
CLEANUP_FAILED = "failed"     # 清理失败且没能排队，需要用户重试

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    entity TEXT NOT NULL,
    attribute TEXT NOT NULL DEFAULT '',
    value TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    utterance TEXT,
    evidence TEXT,
    conflict_with TEXT,
    superseded_by TEXT,
    scope TEXT,
    source_session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_owner ON memories(owner_id);
CREATE INDEX IF NOT EXISTS idx_memories_owner_entity ON memories(owner_id, entity);
CREATE TABLE IF NOT EXISTS memory_cleanup_tasks (
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    PRIMARY KEY (owner_id, session_id)
);
"""

# 旧库缺列时用带默认值的 ALTER TABLE 补上，重复执行无副作用
_MIGRATION_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'preference'",
    "status": "TEXT NOT NULL DEFAULT 'active'",
    "source": "TEXT NOT NULL DEFAULT 'user_explicit'",
    "utterance": "TEXT",
    "evidence": "TEXT",
    "conflict_with": "TEXT",
    "attribute": "TEXT NOT NULL DEFAULT ''",
    "superseded_by": "TEXT",
    "scope": "TEXT",
}


class MemoryDisabledError(RuntimeError):
    """归属无法确定，个人记忆整体停用。"""


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now()


def _require_owner(owner_id: str | None) -> str:
    """归属必须是非空字符串，否则停用个人记忆。"""
    if owner_id is None:
        raise MemoryDisabledError("归属无法确定（缺少 X-Client-Id），个人记忆已停用")
    text = str(owner_id).strip()
    if not text:
        raise MemoryDisabledError("归属无法确定（X-Client-Id 为空），个人记忆已停用")
    return text


def _clean_text(value, field: str, max_len: int) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError(f"{field} 不能为空")
    if len(text) > max_len:
        raise ValueError(f"{field} 超过 {max_len} 字上限（实际 {len(text)}）")
    return text


def _parse_iso(value: str | None, field: str) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return datetime.fromisoformat(str(value).strip())
    except ValueError as e:
        raise ValueError(f"{field} 不是合法的 ISO 时间：{value}") from e


def to_utc(value: datetime) -> datetime:
    """把任意时间统一成带时区的 UTC，只用于比较（M1-4a）。

    无时区的值按服务器本地时间解释：created_at、updated_at 与默认 now 都来自
    datetime.now()，历史记录里的 expires_at 也是按同一口径写的。带时区的值
    （Z 或偏移量）按其自带时区换算。同一时刻的各种写法因此判定一致。
    """
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def parse_instant(value) -> datetime | None:
    """解析 ISO 时间并统一成 UTC；空值或非法值返回 None。"""
    if value is None or str(value).strip() == "":
        return None
    try:
        return to_utc(datetime.fromisoformat(str(value).strip()))
    except (TypeError, ValueError):
        return None


def validate_expires_at(value: str | None) -> None:
    """提交前校验有效期：非法时间直接拒绝，不碰数据库。"""
    _parse_iso(value, "expires_at")


def _require_choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    if value not in allowed:
        raise ValueError(f"{field} 必须是 {allowed} 之一，收到 {value!r}")
    return value


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    with closing(conn.cursor()) as cur:
        cur.executescript(_SCHEMA)
        existing = {row["name"] for row in cur.execute("PRAGMA table_info(memories)")}
        for name, ddl in _MIGRATION_COLUMNS.items():
            if name not in existing:
                cur.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")
    conn.commit()
    return conn


@contextmanager
def _use_conn(conn: sqlite3.Connection | None):
    """有传入连接就复用（提交与回滚由调用方的事务负责）；否则自己开一个，结束时提交。"""
    if conn is not None:
        yield conn
        return
    own = _connect()
    try:
        yield own
        own.commit()
    finally:
        own.close()


@contextmanager
def transaction():
    """一个 SQLite 事务（M1-4j）：块内的读写都传 conn=，正常退出提交，出错（含取消）回滚。"""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _load_json(text: str | None, default):
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def _row_to_dict(row: sqlite3.Row, now: datetime) -> dict:
    expires_at = _parse_iso(row["expires_at"], "expires_at")
    return {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "entity": row["entity"],
        "attribute": row["attribute"],
        "value": row["value"],
        "kind": row["kind"],
        "status": row["status"],
        "source": row["source"],
        "utterance": row["utterance"],
        "evidence": _load_json(row["evidence"], None),
        "conflict_with": _load_json(row["conflict_with"], []),
        "superseded_by": row["superseded_by"],
        "scope": _load_json(row["scope"], {}) or {},
        "source_session_id": row["source_session_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "expires_at": row["expires_at"],
        "expired": bool(expires_at and to_utc(expires_at) <= to_utc(now)),
    }


def add_memory(
    owner_id: str | None,
    entity: str,
    value: str,
    source_session_id: str | None = None,
    expires_at: str | None = None,
    *,
    kind: str,
    status: str,
    source: str,
    attribute: str = "",
    scope: dict | None = None,
    utterance: str | None = None,
    evidence: dict | None = None,
    conflict_with: list[str] | None = None,
    superseded_by: str | None = None,
    now: datetime | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """写入一条记忆。种类、状态、来源必须显式给出，不给默认值。

    存储层不变量：来源只能是「用户明确纠正」；比赛事实必须带工具证据（tool 与 result）。
    更细的校验（证据是否可核实、逐项核对、是否与已有记忆冲突）在 write_guard。
    """
    owner = _require_owner(owner_id)
    entity_text = _clean_text(entity, "entity", MAX_ENTITY_LEN)
    attribute_text = (attribute or "").strip()
    if len(attribute_text) > MAX_ATTRIBUTE_LEN:
        raise ValueError(f"attribute 超过 {MAX_ATTRIBUTE_LEN} 字上限（实际 {len(attribute_text)}）")
    value_text = _clean_text(value, "value", MAX_VALUE_LEN)
    _require_choice(kind, KINDS, "kind")
    _require_choice(status, STATUSES, "status")
    if source not in ALLOWED_SOURCES:
        raise ValueError(f"来源 {source!r} 不允许写入：只接受用户明确纠正")
    if kind == KIND_FACT and not (isinstance(evidence, dict) and evidence.get("tool") and "result" in evidence):
        raise ValueError("比赛事实必须附带工具证据（至少含 tool 与 result）")
    if scope is not None and not isinstance(scope, dict):
        raise ValueError("scope 必须是字典")
    if utterance is not None:
        utterance = _clean_text(utterance, "utterance", MAX_UTTERANCE_LEN)
    _parse_iso(expires_at, "expires_at")

    moment = _now(now)
    stamp = moment.isoformat()
    record_id = f"mem_{uuid.uuid4().hex[:12]}"
    with _use_conn(conn) as db:
        db.execute(
            "INSERT INTO memories (id, owner_id, entity, attribute, value, kind, status, source,"
            " utterance, evidence, conflict_with, superseded_by, scope, source_session_id,"
            " created_at, updated_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id, owner, entity_text, attribute_text, value_text, kind, status, source,
                utterance,
                json.dumps(evidence, ensure_ascii=False) if evidence is not None else None,
                json.dumps(list(conflict_with or []), ensure_ascii=False),
                superseded_by,
                json.dumps(scope or {}, ensure_ascii=False),
                (source_session_id or None), stamp, stamp, (expires_at or None),
            ),
        )
        if conn is None:
            db.commit()
        row = db.execute("SELECT * FROM memories WHERE id = ?", (record_id,)).fetchone()
    return _row_to_dict(row, moment)


def get_memory(
    memory_id: str,
    owner_id: str | None,
    *,
    include_expired: bool = False,
    status: str | None = None,
    now: datetime | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict | None:
    """按 id 读取一条记忆。归属不符、已过期（默认）或状态不符都返回 None。"""
    owner = _require_owner(owner_id)
    moment = _now(now)
    with _use_conn(conn) as db:
        row = db.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
    if row is None:
        return None
    record = _row_to_dict(row, moment)
    if status is not None and record["status"] != status:
        return None
    if record["expired"] and not include_expired:
        return None
    return record


def list_memories(
    owner_id: str | None,
    entity: str | None = None,
    *,
    include_expired: bool = False,
    status: str | None = None,
    now: datetime | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """列出某位用户的记忆，可按实体与状态过滤。永远只返回该 owner 自己的记录。"""
    owner = _require_owner(owner_id)
    moment = _now(now)
    sql = "SELECT * FROM memories WHERE owner_id = ?"
    params: list = [owner]
    if entity is not None:
        sql += " AND entity = ?"
        params.append(str(entity).strip())
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY created_at ASC"
    with _use_conn(conn) as db:
        rows = db.execute(sql, params).fetchall()
    records = [_row_to_dict(r, moment) for r in rows]
    if include_expired:
        return records
    return [r for r in records if not r["expired"]]


def list_injectable(
    owner_id: str | None,
    entity: str | None = None,
    *,
    now: datetime | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """可注入的记忆：状态为生效且未过期。待核、已替代、已撤销的记录都不会出现在这里。"""
    return list_memories(owner_id, entity, include_expired=False, status=STATUS_ACTIVE,
                         now=now, conn=conn)


def update_memory(
    memory_id: str,
    owner_id: str | None,
    *,
    value: str | None = None,
    expires_at: str | None = None,
    status: str | None = None,
    conflict_with: list[str] | None = None,
    superseded_by: str | None = None,
    now: datetime | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict | None:
    """更新值、有效期、状态、冲突引用或替代引用。归属不符返回 None；实体、属性与种类不可改。

    各参数为 None 表示不改；superseded_by 传 None 不会清空已有的替代引用。
    """
    owner = _require_owner(owner_id)
    if all(x is None for x in (value, expires_at, status, conflict_with, superseded_by)):
        raise ValueError("update_memory 至少要给出 value、expires_at、status、conflict_with 或 superseded_by 之一")
    if status is not None:
        _require_choice(status, STATUSES, "status")
    _parse_iso(expires_at, "expires_at")

    moment = _now(now)
    with _use_conn(conn) as db:
        row = db.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
        if row is None:
            return None
        new_value = row["value"] if value is None else _clean_text(value, "value", MAX_VALUE_LEN)
        new_expires = row["expires_at"] if expires_at is None else (expires_at or None)
        new_status = row["status"] if status is None else status
        new_conflict = (
            row["conflict_with"] if conflict_with is None
            else json.dumps(list(conflict_with), ensure_ascii=False)
        )
        new_superseded = row["superseded_by"] if superseded_by is None else superseded_by
        db.execute(
            "UPDATE memories SET value = ?, expires_at = ?, status = ?, conflict_with = ?,"
            " superseded_by = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
            (new_value, new_expires, new_status, new_conflict, new_superseded,
             moment.isoformat(), memory_id, owner),
        )
        if conn is None:
            db.commit()
        updated = db.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
    return _row_to_dict(updated, moment)


def set_attribute(memory_id: str, owner_id: str | None, attribute: str) -> dict | None:
    """改写属性。只用于把历史别名归一到规范键（M1-2d），不算内容更新，不动 updated_at。"""
    owner = _require_owner(owner_id)
    text = (attribute or "").strip()
    if len(text) > MAX_ATTRIBUTE_LEN:
        raise ValueError(f"attribute 超过 {MAX_ATTRIBUTE_LEN} 字上限（实际 {len(text)}）")
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE memories SET attribute = ? WHERE id = ? AND owner_id = ?",
            (text, memory_id, owner),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
    return _row_to_dict(updated, _now())


def delete_memory(memory_id: str, owner_id: str | None) -> bool:
    """删除一条记忆。归属不符返回 False。"""
    owner = _require_owner(owner_id)
    with closing(_connect()) as conn:
        cur = conn.execute(
            "DELETE FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        )
        conn.commit()
        return cur.rowcount > 0


# ---- 删除来源会话时的清理与重试队列（M1-4c）----

def delete_memories_by_session(owner_id: str | None, session_id: str,
                               *, now: datetime | None = None) -> tuple[list[str], int]:
    """物理删除来源为该会话的本人记忆，并清掉本人其他记录里指向它们的引用。

    只动本人的记录：其他用户即使有记录标着同一个来源会话也不受影响。删除与清引用
    在同一个事务里完成，返回 (删除的记录 id, 修正过引用的记录数)。
    """
    owner = _require_owner(owner_id)
    session = str(session_id or "").strip()
    if not session:
        return [], 0
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT id FROM memories WHERE owner_id = ? AND source_session_id = ?",
            (owner, session),
        ).fetchall()
        ids = [row["id"] for row in rows]
        if not ids:
            return [], 0
        removed = set(ids)
        conn.execute(
            "DELETE FROM memories WHERE owner_id = ? AND source_session_id = ?", (owner, session)
        )
        fixed = 0
        others = conn.execute(
            "SELECT id, conflict_with, superseded_by FROM memories WHERE owner_id = ?", (owner,)
        ).fetchall()
        for row in others:
            conflict = _load_json(row["conflict_with"], [])
            conflict = conflict if isinstance(conflict, list) else []
            kept = [i for i in conflict if i not in removed]
            superseded_by = row["superseded_by"]
            new_superseded = None if superseded_by in removed else superseded_by
            if kept == conflict and new_superseded == superseded_by:
                continue
            conn.execute(
                "UPDATE memories SET conflict_with = ?, superseded_by = ?"
                " WHERE id = ? AND owner_id = ?",
                (json.dumps(kept, ensure_ascii=False), new_superseded, row["id"], owner),
            )
            fixed += 1
        conn.commit()
    return ids, fixed


def enqueue_cleanup_task(owner_id: str | None, session_id: str, *,
                         error: str | None = None, now: datetime | None = None) -> None:
    """登记一条待清理任务。同一用户同一会话只留一条，重复登记只更新错误信息。"""
    owner = _require_owner(owner_id)
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO memory_cleanup_tasks (owner_id, session_id, queued_at, attempts, last_error)"
            " VALUES (?, ?, ?, 0, ?)"
            " ON CONFLICT(owner_id, session_id) DO UPDATE SET last_error = excluded.last_error",
            (owner, str(session_id), _now(now).isoformat(), error),
        )
        conn.commit()


def list_cleanup_tasks(owner_id: str | None) -> list[dict]:
    """某位用户排队中的清理任务，按登记时间排序。"""
    owner = _require_owner(owner_id)
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT session_id, queued_at, attempts, last_error FROM memory_cleanup_tasks"
            " WHERE owner_id = ? ORDER BY queued_at ASC",
            (owner,),
        ).fetchall()
    return [dict(row) for row in rows]


def remove_cleanup_task(owner_id: str | None, session_id: str) -> None:
    owner = _require_owner(owner_id)
    with closing(_connect()) as conn:
        conn.execute(
            "DELETE FROM memory_cleanup_tasks WHERE owner_id = ? AND session_id = ?",
            (owner, str(session_id)),
        )
        conn.commit()


def mark_cleanup_task_failed(owner_id: str | None, session_id: str, error: str, *,
                             now: datetime | None = None) -> None:
    """记一次重试失败：任务留在队列里，下次再试。"""
    owner = _require_owner(owner_id)
    with closing(_connect()) as conn:
        conn.execute(
            "UPDATE memory_cleanup_tasks SET attempts = attempts + 1, last_error = ?"
            " WHERE owner_id = ? AND session_id = ?",
            (str(error), owner, str(session_id)),
        )
        conn.commit()


def run_cleanup_tasks(owner_id: str | None, *, now: datetime | None = None) -> dict:
    """把某位用户排队中的清理任务跑完。

    返回 {"done": {会话 id: [删除的记录 id]}, "pending": [仍然排队的会话 id]}。
    单条任务失败不影响其他任务：失败的任务留在队列里，下次再试。
    """
    owner = _require_owner(owner_id)
    done: dict[str, list[str]] = {}
    pending: list[str] = []
    for task in list_cleanup_tasks(owner):
        session_id = task["session_id"]
        try:
            removed, _ = delete_memories_by_session(owner, session_id, now=now)
        except Exception as e:  # noqa: BLE001
            mark_cleanup_task_failed(owner, session_id, str(e), now=now)
            pending.append(session_id)
            continue
        remove_cleanup_task(owner, session_id)
        done[session_id] = removed
    return {"done": done, "pending": pending}
