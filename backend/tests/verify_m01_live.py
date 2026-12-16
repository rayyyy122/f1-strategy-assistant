"""M0-1 线上实测脚本：对本地后端真实调用，验证追问沿用场次与切站清理。

运行（后端已重启、加载最新代码）：
    PYTHONPATH=$PWD python backend/tests/verify_m01_live.py

history 故意传空列表：这样继承只能来自后端工作记忆，路由器的历史兜底不参与。
"""

import json
import sys
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8000"
CLIENT_ID = "m01-live-verify"


def _api_key() -> str:
    for line in Path(".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("FRONTEND_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def chat(prompt: str, session_id: str | None) -> tuple[str, list[dict]]:
    headers = {"X-API-Key": _api_key(), "X-Client-Id": CLIENT_ID}
    payload = {"prompt": prompt, "session_id": session_id, "history": []}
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


def summarize(label: str, events: list[dict]) -> dict:
    types = [e.get("type") for e in events]
    out: dict = {"label": label, "events": len(events)}
    for e in events:
        t = e.get("type")
        if t == "comparison_card":
            c = e.get("comparison", {})
            out["comparison"] = f"{c.get('season')} R{c.get('round')}"
        elif t == "clarification_needed":
            out["clarification"] = e.get("message")
        elif t == "error":
            out["error"] = e.get("message")
        elif t == "agent_text" and e.get("agent") == "synthesis":
            out.setdefault("synthesis_preview", str(e.get("delta", ""))[:80].replace("\n", " "))
    print(f"[{label}] events={len(events)} " + json.dumps({k: v for k, v in out.items() if k != 'label'}, ensure_ascii=False))
    print(f"    types={sorted(set(types))}")
    return out


def main() -> int:
    sid, ev1 = chat("复盘 2026 摩纳哥大奖赛", None)
    r1 = summarize("T1 复盘 2026 摩纳哥", ev1)

    sid, ev2 = chat("那实际结果呢？", sid)
    r2 = summarize("T2 追问实际结果（应沿用摩纳哥）", ev2)

    sid, ev3 = chat("复盘 2026 英国大奖赛", sid)
    r3 = summarize("T3 切站到 2026 英国", ev3)

    sid, ev4 = chat("那实际结果呢？", sid)
    r4 = summarize("T4 追问实际结果（应沿用英国）", ev4)

    print(f"\nsession={sid}")
    ok = True
    if r1.get("comparison") and r2.get("comparison") == r1.get("comparison"):
        print("PASS  T2 沿用了 T1 已确认的场次")
    else:
        ok = False
        print(f"FAIL  T2 未沿用 T1：T1={r1.get('comparison')} T2={r2.get('comparison')}")
    if r3.get("comparison") and r3.get("comparison") != r1.get("comparison"):
        print("PASS  T3 切到了另一站")
    else:
        ok = False
        print(f"FAIL  T3 未切站：T1={r1.get('comparison')} T3={r3.get('comparison')}")
    if r3.get("comparison") and r4.get("comparison") == r3.get("comparison"):
        print("PASS  T4 沿用了 T3 的场次")
    else:
        ok = False
        print(f"FAIL  T4 未沿用 T3：T3={r3.get('comparison')} T4={r4.get('comparison')}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
