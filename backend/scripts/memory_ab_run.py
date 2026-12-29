"""长期记忆对照评估（M1-5）的命令行入口。

    PYTHONPATH=$PWD python -m backend.scripts.memory_ab_run
    PYTHONPATH=$PWD python -m backend.scripts.memory_ab_run --out reports/memory_ab_20261229.json

退出码：全部用例通过且验收项满足为 0，否则为 1。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..eval import memory_ab


def main() -> int:
    parser = argparse.ArgumentParser(description="长期记忆对照评估（M1-5）")
    parser.add_argument("--out", help="把完整报告写到该 JSON 文件")
    args = parser.parse_args()

    report = memory_ab.run_evaluation()
    print(memory_ab.format_summary(report))
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告已写入 {path}")
    return 0 if report["acceptance"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
