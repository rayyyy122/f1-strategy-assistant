"""M0-2 线上实测：服务重启后，旧会话追问仍沿用历史里的场次。

两阶段，中间需要重启后端（清空进程内工作记忆）：
    PYTHONPATH=$PWD python backend/tests/verify_m02_restart.py seed
    # 重启后端
    PYTHONPATH=$PWD python backend/tests/verify_m02_restart.py probe
"""

import json
import sys
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8000"
CLIENT_ID = "m02-live-verify"
SESSIONS_DIR = Path("data/sessions")


def _api_key() -> str:
    for line in Path(".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("FRONTEND_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def chat(prompt: str, session_id: str | None, history: list[dict]) -> tuple[str, list[dict]]:
    headers = {"X-API-Key": _api_key(), "X-Client-Id": CLIENT_ID}
    payload = {"prompt": prompt, "session_id": session_id, "history": history}
    events: list[dict] = []
    sid = session_id or ""
    with httpx.stream("POST", f"{BASE}/api/chat", json=payload, headers=headers, timeout=600) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            events.append(ev)
            if ev.get("type") == "session_meta":
                sid = ev.get("session_id", sid)
    return sid, events


def race_of(events: list[dict]) -> str | None:
    for e in events:
        if e.get("type") == "comparison_card":
            c = e.get("comparison", {})
            return f"{c.get('season')} R{c.get('round')}"
    return None


def history_from_session(session_id: str) -> list[dict]:
    """按前端的做法构造 history：最近 10 条 user/assistant 消息。"""
    data = json.loads((SESSIONS_DIR / f"{session_id}.json").read_text(encoding="utf-8"))
    msgs = [m for m in data.get("messages", []) if m.get("role") in ("user", "assistant")]
    return [{"role": m["role"], "content": m.get("content", "")} for m in msgs[-10:]]


def main() -> int:
    phase = sys.argv[1] if len(sys.argv) > 1 else ""
    if phase == "seed":
        sid, events = chat("复盘 2026 摩纳哥大奖赛", None, [])
        print(f"seed session={sid} race={race_of(events)}")
        Path("/tmp/m02_session_id").write_text(sid, encoding="utf-8")
        return 0 if race_of(events) else 1

    if phase == "probe":
        sid = Path("/tmp/m02_session_id").read_text(encoding="utf-8").strip()
        history = history_from_session(sid)
        print(f"probe session={sid} history={len(history)} 条")
        _, events = chat("那实际结果呢？", sid, history)
        race = race_of(events)
        clarified = any(e.get("type") == "clarification_needed" for e in events)
        print(f"probe race={race} clarified={clarified}")
        if race == "2026 R6" and not clarified:
            print("PASS  重启后追问沿用了历史里的 2026 摩纳哥（R6）")
            return 0
        print("FAIL  重启后未沿用历史场次")
        return 1

    print("用法：verify_m02_restart.py seed|probe")
    return 2


if __name__ == "__main__":
    sys.exit(main())
