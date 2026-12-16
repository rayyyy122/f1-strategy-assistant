"""M0-3 线上实测：跑一场真实赛前分析，核对新轨迹的 evidence 字段。

运行（后端已重启、加载最新代码）：
    PYTHONPATH=$PWD python backend/tests/verify_m03_evidence.py

会真实消耗 LLM token（一场完整 4-Agent 分析）。
"""

import json
import sys
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8000"
CLIENT_ID = "m03-live-verify"
PROMPT = "分析 2026 摩纳哥大奖赛法拉利勒克莱尔的轮胎策略"


def _api_key() -> str:
    for line in Path(".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("FRONTEND_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def run_analysis() -> list[dict]:
    headers = {"X-API-Key": _api_key(), "X-Client-Id": CLIENT_ID}
    payload = {"prompt": PROMPT, "history": []}
    events: list[dict] = []
    with httpx.stream("POST", f"{BASE}/api/chat", json=payload, headers=headers, timeout=900) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def main() -> int:
    events = run_analysis()
    types = [e.get("type") for e in events]
    has_strategy = "strategy_card" in types
    clarified = any(e.get("type") == "clarification_needed" for e in events)
    errors = [e.get("message") for e in events if e.get("type") == "error"]
    usage = next((e.get("usage") for e in events if e.get("type") == "complete"), {})
    print(f"分析完成：events={len(events)} strategy_card={has_strategy} "
          f"clarification={clarified} errors={errors} usage={usage}")

    if not has_strategy:
        print("FAIL  没有产出策略卡片，无法核对轨迹")
        return 1

    from backend.config import TRACE_DIR
    from backend.eval.consistency import evaluate_trace

    files = sorted(TRACE_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if not files:
        print("FAIL  data/traces 里没有轨迹")
        return 1
    trace_path = files[-1]
    trace = json.loads(trace_path.read_text(encoding="utf-8").strip().splitlines()[-1])

    evidence = trace.get("evidence") or []
    print(f"\n轨迹 {trace['trace_id']}（{trace_path.name}）")
    print(f"evidence 记录数: {len(evidence)}")
    for rec in evidence:
        result = rec.get("result")
        keys = sorted(result)[:8] if isinstance(result, dict) else type(result).__name__
        print(f"  - [{rec.get('agent')}] {rec.get('tool')} | 来源={rec.get('source')} | "
              f"时间={rec.get('called_at')} | 入参={sorted(rec.get('params', {}))} | "
              f"结果={keys}{' | 压缩' if rec.get('truncated') else ''}"
              f"{' | 错误=' + rec['error'] if rec.get('error') else ''}")

    report = evaluate_trace(trace)
    r9 = next(r for r in report.results if r.rule_id == "R9")
    print(f"\n自洽分 {report.score} / 100，覆盖率 {report.coverage * 100:.0f}%")
    print(f"R9 引用数字溯源: {r9.status} — {r9.detail}")
    for d in (r9.evidence.get("details") or [])[:6]:
        refs = d.get("evidence_refs") or []
        ref = f"{refs[0].get('tool')}@{refs[0].get('path')}" if refs else d.get("reason", "")
        print(f"    {d['status']:<9} {d['raw']:<12} 字段={d.get('field', '-')}  {ref}")

    ok = bool(evidence) and all(
        rec.get("tool") and rec.get("source") and rec.get("called_at") for rec in evidence
    )
    print("\nPASS  新轨迹带工具证据（工具名/来源/时间齐全）" if ok else "\nFAIL  证据字段不完整")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
