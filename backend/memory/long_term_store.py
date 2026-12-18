"""长期记忆存储（Phase 1 / M1-1）——用户明确纠正的持久化，带归属隔离。

只负责「存与隔离」，不做内容校验（M1-2）、检索注入（M1-3）与用户控制（M1-4）。

设计要点：
- 归属（owner_id）来自请求的 X-Client-Id。它是浏览器 localStorage 里的匿名 id，
  由客户端提供、没有鉴权：隔离能防「串号」，不能防伪造；换浏览器或清掉
  localStorage 就成了新用户，旧记忆取不回来。
- 归属无法确定（owner_id 为空）时，个人记忆整体停用：读、写、改、删全部拒绝，
  不设「匿名共享桶」，避免把不同人的纠正混在一起。
- 读、改、删一律按 (id, owner_id) 过滤；归属不符等同于不存在，不泄露存在性。
- 每条记录写入时间与有效期；过期记录默认不返回，也不物理删除（清理留到 M1-4）。
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ..config import DATABASE_PATH

DB_PATH: Path = DATABASE_PATH

MAX_ENTITY_LEN = 200
MAX_VALUE_LEN = 1000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    entity TEXT NOT NULL,
    value TEXT NOT NULL,
    source_session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_owner ON memories(owner_id);
CREATE INDEX IF NOT EXISTS idx_memories_owner_entity ON memories(owner_id, entity);
"""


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


def _clean_text(value: str | None, field: str, max_len: int) -> str:
    text = (value or "").strip()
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


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    with closing(conn.cursor()) as cur:
        cur.executescript(_SCHEMA)
    conn.commit()
    return conn


def _row_to_dict(row: sqlite3.Row, now: datetime) -> dict:
    expires_at = _parse_iso(row["expires_at"], "expires_at")
    return {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "entity": row["entity"],
        "value": row["value"],
        "source_session_id": row["source_session_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "expires_at": row["expires_at"],
        "expired": bool(expires_at and expires_at <= now),
    }


def add_memory(
    owner_id: str | None,
    entity: str,
    value: str,
    source_session_id: str | None = None,
    expires_at: str | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    """写入一条记忆。归属为空时抛 MemoryDisabledError。"""
    owner = _require_owner(owner_id)
    entity_text = _clean_text(entity, "entity", MAX_ENTITY_LEN)
    value_text = _clean_text(value, "value", MAX_VALUE_LEN)
    _parse_iso(expires_at, "expires_at")

    moment = _now(now)
    stamp = moment.isoformat()
    record_id = f"mem_{uuid.uuid4().hex[:12]}"
    with closing(_connect()) as conn:
        conn.execute(
            "INSERT INTO memories (id, owner_id, entity, value, source_session_id,"
            " created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id, owner, entity_text, value_text,
                (source_session_id or None), stamp, stamp,
                (expires_at or None),
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (record_id,)).fetchone()
    return _row_to_dict(row, moment)


def get_memory(
    memory_id: str,
    owner_id: str | None,
    *,
    include_expired: bool = False,
    now: datetime | None = None,
) -> dict | None:
    """按 id 读取一条记忆。归属不符或已过期（默认）都返回 None。"""
    owner = _require_owner(owner_id)
    moment = _now(now)
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
    if row is None:
        return None
    record = _row_to_dict(row, moment)
    if record["expired"] and not include_expired:
        return None
    return record


def list_memories(
    owner_id: str | None,
    entity: str | None = None,
    *,
    include_expired: bool = False,
    now: datetime | None = None,
) -> list[dict]:
    """列出某位用户的记忆，可按实体过滤。永远只返回该 owner 自己的记录。"""
    owner = _require_owner(owner_id)
    moment = _now(now)
    sql = "SELECT * FROM memories WHERE owner_id = ?"
    params: list = [owner]
    if entity is not None:
        sql += " AND entity = ?"
        params.append(str(entity).strip())
    sql += " ORDER BY created_at ASC"
    with closing(_connect()) as conn:
        rows = conn.execute(sql, params).fetchall()
    records = [_row_to_dict(r, moment) for r in rows]
    if include_expired:
        return records
    return [r for r in records if not r["expired"]]


def update_memory(
    memory_id: str,
    owner_id: str | None,
    *,
    value: str | None = None,
    expires_at: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """更新值与有效期。归属不符返回 None；实体不可改（改实体请删了重写）。"""
    owner = _require_owner(owner_id)
    if value is None and expires_at is None:
        raise ValueError("update_memory 至少要给出 value 或 expires_at")
    _parse_iso(expires_at, "expires_at")

    moment = _now(now)
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
        if row is None:
            return None
        new_value = row["value"] if value is None else _clean_text(value, "value", MAX_VALUE_LEN)
        new_expires = row["expires_at"] if expires_at is None else (expires_at or None)
        conn.execute(
            "UPDATE memories SET value = ?, expires_at = ?, updated_at = ?"
            " WHERE id = ? AND owner_id = ?",
            (new_value, new_expires, moment.isoformat(), memory_id, owner),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        ).fetchone()
    return _row_to_dict(updated, moment)


def delete_memory(memory_id: str, owner_id: str | None) -> bool:
    """删除一条记忆。归属不符返回 False。"""
    owner = _require_owner(owner_id)
    with closing(_connect()) as conn:
        cur = conn.execute(
            "DELETE FROM memories WHERE id = ? AND owner_id = ?", (memory_id, owner)
        )
        conn.commit()
        return cur.rowcount > 0
