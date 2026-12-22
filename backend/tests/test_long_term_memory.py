"""M1-1 回归测试：长期记忆的存储与归属隔离。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_long_term_memory.py
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.memory import long_term_store as store

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def expect_disabled(name: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except store.MemoryDisabledError:
        check(name, True)
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
    else:
        check(name, False, "没有停用")


def expect_value_error(name: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except ValueError:
        check(name, True)
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
    else:
        check(name, False, "没有拒绝")


ALICE = "client_alice"
BOB = "client_bob"


def add(*args, **kwargs):
    """M1-2 起 add_memory 要求显式给出种类、状态与来源；这里统一用「用户明确纠正」。"""
    kwargs.setdefault("kind", store.KIND_PREFERENCE)
    kwargs.setdefault("status", store.STATUS_ACTIVE)
    kwargs.setdefault("source", store.SOURCE_USER_EXPLICIT)
    return store.add_memory(*args, **kwargs)


# ---- 1. 写入与读取：字段齐全 ----

def test_write_and_read():
    print("test_write_and_read")
    rec = add(ALICE, "红牛", "Red Bull Racing", source_session_id="sess_abc")
    check("返回 id", bool(rec["id"]) and rec["id"].startswith("mem_"), rec["id"])
    check("归属写对", rec["owner_id"] == ALICE)
    check("实体与值", (rec["entity"], rec["value"]) == ("红牛", "Red Bull Racing"))
    check("来源会话写对", rec["source_session_id"] == "sess_abc")
    check("写入时间已记录", bool(rec["created_at"]))
    check("更新时间已记录", bool(rec["updated_at"]))
    check("无有效期时为长期有效", rec["expires_at"] is None and rec["expired"] is False)

    got = store.get_memory(rec["id"], ALICE)
    check("按 id 读回", got is not None and got["value"] == "Red Bull Racing")
    check("读回内容与写入一致", got == rec, str(got))


# ---- 2. 归属隔离：他人读不到、改不了、删不掉 ----

def test_ownership_isolation():
    print("test_ownership_isolation")
    rec = add(ALICE, "红牛", "Red Bull Racing", source_session_id="sess_a")
    other = add(BOB, "红牛", "Racing Bulls", source_session_id="sess_b")

    check("他人读不到", store.get_memory(rec["id"], BOB) is None)
    check("他人改不了", store.update_memory(rec["id"], BOB, value="被篡改") is None)
    check("他人删不掉", store.delete_memory(rec["id"], BOB) is False)
    check("原记录未被改动", store.get_memory(rec["id"], ALICE)["value"] == "Red Bull Racing")

    alice_list = store.list_memories(ALICE)
    bob_list = store.list_memories(BOB)
    check("自己的列表只有自己的", {r["id"] for r in alice_list} == {rec["id"]}, str(alice_list))
    check("他人列表只有他人的", {r["id"] for r in bob_list} == {other["id"]}, str(bob_list))
    check("同实体不串号", store.list_memories(BOB, entity="红牛")[0]["value"] == "Racing Bulls")


# ---- 3. 归属无法确定 → 个人记忆停用 ----

def test_unknown_owner_disables_memory():
    print("test_unknown_owner_disables_memory")
    for owner in (None, "", "   "):
        label = repr(owner)
        expect_disabled(f"写入停用 {label}", add, owner, "红牛", "Red Bull Racing")
        expect_disabled(f"读取停用 {label}", store.get_memory, "mem_x", owner)
        expect_disabled(f"列表停用 {label}", store.list_memories, owner)
        expect_disabled(f"更新停用 {label}", store.update_memory, "mem_x", owner, value="x")
        expect_disabled(f"删除停用 {label}", store.delete_memory, "mem_x", owner)


# ---- 4. 有效期 ----

def test_expiry():
    print("test_expiry")
    now = datetime(2026, 12, 18, 12, 0, 0)
    past = (now - timedelta(days=1)).isoformat()
    future = (now + timedelta(days=30)).isoformat()

    expired = add(ALICE, "旧说法", "已过期", expires_at=past, now=now)
    alive = add(ALICE, "新说法", "仍有效", expires_at=future, now=now)
    forever = add(ALICE, "长期", "无有效期", now=now)

    check("过期记录默认读不到", store.get_memory(expired["id"], ALICE, now=now) is None)
    got = store.get_memory(expired["id"], ALICE, include_expired=True, now=now)
    check("显式包含过期时能读到", got is not None and got["expired"] is True, str(got))
    check("未过期记录正常读到", store.get_memory(alive["id"], ALICE, now=now) is not None)
    check("无有效期记录正常读到", store.get_memory(forever["id"], ALICE, now=now) is not None)

    ids = {r["id"] for r in store.list_memories(ALICE, now=now)}
    check("列表默认过滤过期", ids == {alive["id"], forever["id"]}, str(ids))
    all_ids = {r["id"] for r in store.list_memories(ALICE, include_expired=True, now=now)}
    check("列表可显式包含过期", all_ids == {expired["id"], alive["id"], forever["id"]}, str(all_ids))

    later = now + timedelta(days=31)
    check("到期后变为过期", store.get_memory(alive["id"], ALICE, now=later) is None)


# ---- 5. 更新 ----

def test_update():
    print("test_update")
    rec = add(ALICE, "红牛", "Red Bull Racing", now=datetime(2026, 12, 18, 12, 0, 0))
    updated = store.update_memory(
        rec["id"], ALICE, value="Red Bull Racing（更正）", now=datetime(2026, 12, 18, 13, 0, 0)
    )
    check("值已更新", updated["value"] == "Red Bull Racing（更正）")
    check("写入时间不变", updated["created_at"] == rec["created_at"])
    check("更新时间已推进", updated["updated_at"] > rec["updated_at"], updated["updated_at"])
    check("实体未被改动", updated["entity"] == "红牛")

    with_expiry = store.update_memory(rec["id"], ALICE, expires_at="2027-01-01T00:00:00")
    check("可设置有效期", with_expiry["expires_at"] == "2027-01-01T00:00:00")
    check("值在只改有效期时保持不变", with_expiry["value"] == "Red Bull Racing（更正）")

    expect_value_error("空更新被拒绝", store.update_memory, rec["id"], ALICE)
    expect_value_error("空值被拒绝", store.update_memory, rec["id"], ALICE, value="   ")


# ---- 6. 删除 ----

def test_delete():
    print("test_delete")
    rec = add(ALICE, "红牛", "Red Bull Racing")
    check("他人删不掉", store.delete_memory(rec["id"], BOB) is False)
    check("记录仍在", store.get_memory(rec["id"], ALICE) is not None)
    check("自己删除成功", store.delete_memory(rec["id"], ALICE) is True)
    check("删除后读不到", store.get_memory(rec["id"], ALICE) is None)
    check("重复删除返回 False", store.delete_memory(rec["id"], ALICE) is False)
    check("不存在的 id 返回 False", store.delete_memory("mem_不存在", ALICE) is False)


# ---- 7. 写入校验 ----

def test_validation():
    print("test_validation")
    expect_value_error("空实体被拒绝", add, ALICE, "   ", "值")
    expect_value_error("空值被拒绝", add, ALICE, "红牛", "")
    expect_value_error(
        "超长实体被拒绝", add, ALICE, "x" * (store.MAX_ENTITY_LEN + 1), "值"
    )
    expect_value_error(
        "超长值被拒绝", add, ALICE, "红牛", "x" * (store.MAX_VALUE_LEN + 1)
    )
    expect_value_error("非法有效期被拒绝", add, ALICE, "红牛", "值", None, "明天")
    check("写入前后后空白被清理",
          add(ALICE, "  红牛  ", "  Red Bull Racing  ")["entity"] == "红牛")


# ---- 8. 持久化与按实体过滤 ----

def test_persistence_and_entity_filter():
    print("test_persistence_and_entity_filter")
    a = add(ALICE, "红牛", "Red Bull Racing")
    b = add(ALICE, "轮胎", "中性胎")
    check("数据库文件已落盘", store.DB_PATH.exists(), str(store.DB_PATH))

    # 每次调用都新开连接，这里再读一遍验证不是内存态
    check("重开连接仍能读到", store.get_memory(a["id"], ALICE) is not None)
    same = {r["id"] for r in store.list_memories(ALICE, entity="红牛")}
    check("按实体过滤", same == {a["id"]}, str(same))
    other = {r["id"] for r in store.list_memories(ALICE, entity="轮胎")}
    check("另一实体互不混入", other == {b["id"]}, str(other))
    check("不存在的实体返回空", store.list_memories(ALICE, entity="不存在") == [])


# ---- 9. 有效期的时区处理（M1-4a）----

def test_expiry_timezones():
    print("test_expiry_timezones")
    utc_now = datetime(2030, 1, 1, 0, 30, tzinfo=timezone.utc)

    # 同一时刻的三种写法：Z、带偏移量、跨日的负偏移量
    same_instant = (
        "2030-01-01T00:00:00Z",
        "2030-01-01T08:00:00+08:00",
        "2029-12-31T19:00:00-05:00",
    )
    records = [
        add(ALICE, f"说法{i}", f"值{i}", expires_at=text, now=utc_now)
        for i, text in enumerate(same_instant)
    ]
    check("带时区的记录写入后可读",
          [r["expires_at"] for r in records] == list(same_instant), str(records))
    check("同一时刻在 00:30Z 之后都已过期",
          all(r["expired"] for r in records), str([r["expired"] for r in records]))
    earlier = utc_now - timedelta(hours=1)
    check("同一时刻在 23:30Z 之前都未过期",
          all(store.get_memory(r["id"], ALICE, include_expired=True, now=earlier)["expired"] is False
              for r in records))
    check("过期记录不进入可注入列表", store.list_injectable(ALICE, now=utc_now) == [])

    # 历史无时区记录与带时区记录混存：列表可读，各按口径判定
    add(ALICE, "旧说法", "旧值", expires_at="2020-01-01T00:00:00", now=utc_now)
    future = add(ALICE, "新说法", "新值", expires_at="2031-01-01T00:00:00Z", now=utc_now)
    everything = store.list_memories(ALICE, include_expired=True, now=utc_now)
    check("旧格式与带时区混存时列表可读", len(everything) == 5, str(len(everything)))
    check("只有未过期的记录可注入",
          {r["id"] for r in store.list_injectable(ALICE, now=utc_now)} == {future["id"]})

    # 无时区按本地时间解释：与「同一本地时刻的带时区写法」判定一致
    local_now = datetime(2030, 1, 1, 0, 30)
    local_expiry = datetime(2030, 1, 1, 0, 0)
    naive = add(ALICE, "无时区", "值", expires_at=local_expiry.isoformat(), now=local_now)
    aware = add(ALICE, "同一本地时刻", "值",
                expires_at=local_expiry.astimezone(timezone.utc).isoformat(), now=local_now)
    for label, moment, expected in (
        ("之后", local_now, True),
        ("之前", local_now - timedelta(hours=1), False),
    ):
        a = store.get_memory(naive["id"], ALICE, include_expired=True, now=moment)["expired"]
        b = store.get_memory(aware["id"], ALICE, include_expired=True, now=moment)["expired"]
        check(f"无时区与等价带时区写法在{label}判定一致",
              a is expected and b is expected, f"{a} {b}")

    # 非法时间在提交前拒绝：不写库，原记录与其他记忆仍可用
    count = len(store.list_memories(ALICE, include_expired=True, now=utc_now))
    expect_value_error("非法有效期在写入前被拒",
                       add, ALICE, "红牛", "值", None, "2030-13-45T99:00:00")
    expect_value_error("偏移量越界同样被拒",
                       add, ALICE, "红牛", "值", None, "2030-01-01T00:00:00+25:00")
    expect_value_error("更新时非法有效期被拒",
                       store.update_memory, future["id"], ALICE, expires_at="明天")
    check("拒绝后没有新增记录",
          len(store.list_memories(ALICE, include_expired=True, now=utc_now)) == count)
    check("原记录仍可读",
          store.get_memory(future["id"], ALICE, include_expired=True, now=utc_now)["expires_at"]
          == "2031-01-01T00:00:00Z")


TESTS = (
    test_write_and_read,
    test_ownership_isolation,
    test_unknown_owner_disables_memory,
    test_expiry,
    test_update,
    test_delete,
    test_validation,
    test_persistence_and_entity_filter,
    test_expiry_timezones,
)


def run_isolated(fn) -> None:
    """每个用例用独立的空库，避免上一条用例留下的记录干扰「列表精确相等」断言。"""
    original = store.DB_PATH
    with tempfile.TemporaryDirectory() as tmp:
        store.DB_PATH = Path(tmp) / "test_long_term.db"
        try:
            fn()
        finally:
            store.DB_PATH = original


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
