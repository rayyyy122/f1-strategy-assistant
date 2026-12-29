"""长期记忆真实模型对照评估（M1-5b）的命令行入口。

    PYTHONPATH=$PWD python -m backend.scripts.memory_ab_live_run --out reports/memory_ab_live_20261229.json
    PYTHONPATH=$PWD python -m backend.scripts.memory_ab_live_run --arm on --only cross_session_alias

会调用真实模型并消耗 token。退出码：有失败的轮次为 1，否则为 0。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..eval import memory_ab_live


def main() -> int:
    parser = argparse.ArgumentParser(description="长期记忆真实模型对照评估（M1-5b）")
    parser.add_argument("--out", help="把完整报告写到该 JSON 文件")
    parser.add_argument("--arm", choices=("off", "on", "both"), default="both")
    parser.add_argument("--only", help="只跑这些场景 id，逗号分隔")
    parser.add_argument("--turn-timeout", type=float, default=240.0, help="单轮超时秒数")
    args = parser.parse_args()

    arms = ("off", "on") if args.arm == "both" else (args.arm,)
    only = {s for s in (args.only or "").split(",") if s} or None
    report = memory_ab_live.run_live(arms=arms, only=only, turn_timeout=args.turn_timeout)
    print(memory_ab_live.format_summary(report))
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告已写入 {path}")
    failed = sum(arm["summary"]["failed"] for arm in report["arms"].values())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
