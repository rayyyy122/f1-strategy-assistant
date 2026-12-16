"""自洽分评估 CLI。

用法：
    PYTHONPATH=$PWD python -m backend.scripts.consistency_eval
    PYTHONPATH=$PWD python -m backend.scripts.consistency_eval --path backend/eval/fixtures
    PYTHONPATH=$PWD python -m backend.scripts.consistency_eval --trace-id 2024_R8_xxx
    PYTHONPATH=$PWD python -m backend.scripts.consistency_eval --json out.json
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from backend.eval.consistency import (  # noqa: E402
    NA, PASS, FAIL, WARN, UNVERIFIABLE, RULES, describe_trace, evaluate_trace,
)
from backend.config import TRACE_DIR  # noqa: E402

_ICON = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL", NA: "----", UNVERIFIABLE: "UNVF"}


def parse_trace_text(text: str) -> dict | None:
    """解析轨迹文件内容。

    兼容两种写法：整文件是单个 JSON（手工样例常写成多行缩进），
    或标准 JSONL（每行一条记录，取最后一条，与 trace_store 一致）。
    """
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return json.loads(lines[-1])


def load_traces(path: Path, trace_id: str | None = None) -> list[dict]:
    files = [path] if path.is_file() else sorted(path.glob("*.jsonl"))
    traces: list[dict] = []
    for fp in files:
        try:
            trace = parse_trace_text(fp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"跳过 {fp.name}: {e}")
            continue
        if trace is None:
            continue
        if trace_id and trace.get("trace_id") != trace_id:
            continue
        traces.append(trace)
    return traces


def print_report(report) -> None:
    print(f"\n[{report.trace_id}] 自洽分 {report.score} / 100    可验证覆盖率 {report.coverage * 100:.0f}%")
    for r in report.results:
        tag = "" if r.scored else "  [不计入分数]"
        print(f"  {_ICON[r.status]}  {r.rule_id} {r.name:<14} (w={r.weight})  {r.detail}{tag}")
    for note in report.notes:
        print(f"  note: {note}")


def main() -> None:
    parser = argparse.ArgumentParser(description="计算轨迹自洽分")
    parser.add_argument("--path", type=str, default=None, help="轨迹文件或目录（默认 data/traces）")
    parser.add_argument("--trace-id", type=str, default=None, help="只评估指定 trace_id")
    parser.add_argument("--json", type=str, default=None, help="把结果写入 JSON 文件")
    parser.add_argument("--dump", action="store_true", help="打印评估所依据的关键字段（核对误报用）")
    args = parser.parse_args()

    path = Path(args.path) if args.path else TRACE_DIR
    if not path.exists():
        print(f"路径不存在: {path}")
        sys.exit(1)

    traces = load_traces(path, args.trace_id)
    if not traces:
        print(f"没有找到可评估的轨迹: {path}")
        sys.exit(1)

    reports = [evaluate_trace(t) for t in traces]
    for trace, report in zip(traces, reports):
        if args.dump:
            print(json.dumps(describe_trace(trace), ensure_ascii=False, indent=2))
        print_report(report)

    scores = [r.score for r in reports]
    print(f"\n==== 汇总（{len(reports)} 条）====")
    print(f"平均自洽分: {sum(scores) / len(scores):.1f}")
    print(f"最低 / 最高: {min(scores):.1f} / {max(scores):.1f}")

    print("\n各规则触发率（fail / warn / na / 无法核验）:")
    for rule_id, name, _, scored, _ in RULES:
        statuses = [r.status for rep in reports for r in rep.results if r.rule_id == rule_id]
        n = len(statuses)
        print(f"  {rule_id} {name:<14} fail {statuses.count(FAIL) / n * 100:5.0f}%  "
              f"warn {statuses.count(WARN) / n * 100:5.0f}%  na {statuses.count(NA) / n * 100:5.0f}%  "
              f"无法核验 {statuses.count(UNVERIFIABLE) / n * 100:5.0f}%")

    if args.json:
        out = Path(args.json)
        out.write_text(
            json.dumps([r.to_dict() for r in reports], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\n结果已写入: {out}")


if __name__ == "__main__":
    main()
