"""M1-1 回归测试：会话归属隔离（含无归属旧会话与防覆盖）。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_session_ownership.py
"""

import json
import sys
import tempfile
from pathlib import Path

from backend.memory import session_store

FAILURES: list[str] = []

ALICE = "client_alice"
BOB = "client_bob"


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def expect_permission_error(name: str, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except PermissionError:
        check(name, True)
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
    else:
        check(name, False, "没有拒绝")


def ids(summaries) -> set:
    return {s["id"] for s in summaries}


# ---- 1. 有归属的会话：他人与匿名都碰不到 ----

def test_identified_owner_isolation():
    print("test_identified_owner_isolation")
    a = session_store.create_session(title="A 的会话", owner_id=ALICE)
    b = session_store.create_session(title="B 的会话", owner_id=BOB)

    check("自己读得到", session_store.get_session(a["id"], ALICE) is not None)
    check("他人读不到", session_store.get_session(a["id"], BOB) is None)
    check("匿名读不到有归属的会话", session_store.get_session(a["id"], None) is None)

    check("自己的列表只有自己的", ids(session_store.list_sessions(ALICE)) == {a["id"]})
    check("他人列表只有他人的", ids(session_store.list_sessions(BOB)) == {b["id"]})

    check("他人改不了标题", session_store.update_title(a["id"], "篡改", owner_id=BOB) is False)
    check("标题未被改动", session_store.get_session(a["id"], ALICE)["title"] == "A 的会话")
    check("他人删不掉", session_store.delete_session(a["id"], owner_id=BOB) is False)
    check("会话仍在", session_store.get_session(a["id"], ALICE) is not None)

    msg_id = session_store.append_message(a["id"], "user", "你好", owner_id=ALICE)
    check("他人不能设反馈", session_store.set_feedback(a["id"], msg_id, "like", owner_id=BOB) is False)
    check("自己能设反馈", session_store.set_feedback(a["id"], msg_id, "like", owner_id=ALICE) is True)


# ---- 2. 无归属的旧会话：不再对带身份的请求开放 ----

def test_legacy_ownerless_sessions():
    print("test_legacy_ownerless_sessions")
    legacy = session_store.create_session(title="旧会话", owner_id=None)
    mine = session_store.create_session(title="A 的会话", owner_id=ALICE)

    check("带身份读不到无归属会话", session_store.get_session(legacy["id"], ALICE) is None)
    check("匿名读得到无归属会话", session_store.get_session(legacy["id"], None) is not None)
    check("空串身份等同匿名", session_store.get_session(legacy["id"], "") is not None)

    check("匿名列表只含无归属会话", ids(session_store.list_sessions(None)) == {legacy["id"]})
    check("带身份列表不含无归属会话", ids(session_store.list_sessions(ALICE)) == {mine["id"]})
    check("带身份不能改无归属会话",
          session_store.update_title(legacy["id"], "篡改", owner_id=ALICE) is False)
    check("带身份不能删无归属会话",
          session_store.delete_session(legacy["id"], owner_id=ALICE) is False)


# ---- 3. 写入路径绝不覆盖归属不符的会话 ----

def test_append_message_never_overwrites_foreign_session():
    print("test_append_message_never_overwrites_foreign_session")
    b = session_store.create_session(title="B 的会话", owner_id=BOB)
    session_store.append_message(b["id"], "user", "原始消息", owner_id=BOB)
    path = session_store.SESSIONS_DIR / f"{b['id']}.json"
    before = path.read_text(encoding="utf-8")

    expect_permission_error(
        "向他人会话追加被拒绝",
        session_store.append_message, b["id"], "user", "注入", owner_id=ALICE,
    )
    expect_permission_error(
        "匿名向有归属会话追加被拒绝",
        session_store.append_message, b["id"], "user", "注入", owner_id=None,
    )
    check("会话文件未被覆盖", path.read_text(encoding="utf-8") == before)

    data = json.loads(before)
    check("归属没被改写", data["owner_id"] == BOB)
    check("消息没被追加", len(data["messages"]) == 1)

    session_store.append_message(b["id"], "assistant", "自己的回复", owner_id=BOB)
    check("自己追加正常", len(session_store.get_session(b["id"], BOB)["messages"]) == 2)

    fresh = session_store.append_message("sess_全新", "user", "第一条", owner_id=ALICE)
    check("不存在的会话仍可自动创建", bool(fresh) and session_store.get_session("sess_全新", ALICE) is not None)


# ---- 4. 内部统计不受归属收紧影响 ----

def test_count_sessions_counts_all():
    print("test_count_sessions_counts_all")
    session_store.create_session(title="A", owner_id=ALICE)
    session_store.create_session(title="B", owner_id=BOB)
    session_store.create_session(title="旧", owner_id=None)
    check("总数统计全部会话", session_store.count_sessions() == 3)
    check("匿名列表仍只含无归属的", len(session_store.list_sessions(None)) == 1)


TESTS = (
    test_identified_owner_isolation,
    test_legacy_ownerless_sessions,
    test_append_message_never_overwrites_foreign_session,
    test_count_sessions_counts_all,
)


def run_isolated(fn) -> None:
    original = session_store.SESSIONS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        session_store.SESSIONS_DIR = Path(tmp)
        try:
            fn()
        finally:
            session_store.SESSIONS_DIR = original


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
