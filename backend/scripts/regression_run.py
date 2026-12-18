"""回归集批量运行入口。

用法：
    PYTHONPATH=$PWD python -m backend.scripts.regression_run
    PYTHONPATH=$PWD python -m backend.scripts.regression_run --only pr_monaco_2026_cn,fu_after_restart
    PYTHONPATH=$PWD python -m backend.scripts.regression_run --validate
    PYTHONPATH=$PWD python -m backend.scripts.regression_run --json reports/regression.json

级别：
    --level structural  默认。路由结果、Agent 输出、工具证据全取用例固定值，
                        不打 LLM、不走网络，结果确定。
    --level full        只固定数据源，路由与 Agent 走真实 LLM。会消耗 token，
                        结果随模型波动；用于检查答案质量。

退出码：全部通过为 0；有失败用例或用例文件校验问题为 1。
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from backend.eval.regression import (  # noqa: E402
    CASES_PATH, FULL_EXPECT_PATH, LEVEL_FULL, LEVEL_STRUCTURAL, load_cases,
    load_full_expectations, run_all, validate_cases, validate_full_expectations,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="运行回归集")
    parser.add_argument("--cases", type=str, default=None, help="用例文件路径（默认内置）")
    parser.add_argument("--only", type=str, default=None, help="只跑指定用例 id，逗号分隔")
    parser.add_argument("--level", choices=[LEVEL_STRUCTURAL, LEVEL_FULL], default=LEVEL_STRUCTURAL)
    parser.add_argument("--validate", action="store_true", help="只校验用例文件结构")
    parser.add_argument("--json", type=str, default=None, help="把完整报告写入 JSON")
    args = parser.parse_args()

    path = Path(args.cases) if args.cases else CASES_PATH

    if args.validate:
        bundle = load_cases(path)
        problems = validate_cases(bundle)
        problems += validate_full_expectations(bundle, load_full_expectations())
        if problems:
            print(f"用例文件有 {len(problems)} 个问题：")
            for p in problems:
                print(f"  - {p}")
            sys.exit(1)
        print("用例文件结构校验通过")
        return

    only = [s.strip() for s in args.only.split(",") if s.strip()] if args.only else None
    report = run_all(path=path, level=args.level, only=only)

    for case in report["cases"]:
        mark = "PASS" if case["passed"] else "FAIL"
        print(f"[{mark}] {case['id']:<34} {case['category']:<15} {case['description']}")
        if not case["passed"]:
            for turn in case["turns"]:
                for check in turn["checks"]:
                    if not check["ok"]:
                        print(f"       第{turn['turn']}轮 ✗ {check['name']}  {check['detail']}")

    det = report["scoring_determinism"]
    print(f"\n==== 汇总（{report['level']}，{report['total']} 条）====")
    print(f"通过 {report['passed']} / 失败 {report['failed']}")
    print("分类：" + "，".join(f"{k} {v}" for k, v in sorted(report["categories"].items())))
    print(f"固定轨迹重复评分一致：{'是' if det['ok'] else '否'}（{det['detail']}）")
    if report["validation_problems"]:
        print(f"用例文件问题 {len(report['validation_problems'])} 个：")
        for p in report["validation_problems"]:
            print(f"  - {p}")
    if report.get("full_expect_problems"):
        print(f"full 级预期问题 {len(report['full_expect_problems'])} 个（来自 {FULL_EXPECT_PATH.name}）：")
        for p in report["full_expect_problems"]:
            print(f"  - {p}")

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入: {out}")

    ok = (
        report["failed"] == 0
        and not report["validation_problems"]
        and not report.get("full_expect_problems")
        and det["ok"]
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
