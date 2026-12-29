"""M1-5 回归测试：长期记忆对照评估（关闭 / 开启两臂）。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_memory_ab.py
"""

import sys

from backend.eval import memory_ab

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def _fingerprint(report: dict) -> list:
    """两臂逐用例的结果与观测，用来核对两次运行完全一致。"""
    return [
        (arm, case["case_id"], case["passed"], sorted(case["observations"].items()))
        for arm in ("off", "on")
        for case in report["arms"][arm]["cases"]
    ]


def main() -> int:
    report = memory_ab.run_evaluation()

    for arm, label in (("off", "关闭"), ("on", "开启")):
        for case in report["arms"][arm]["cases"]:
            failed = [c for c in case["checks"] if not c["ok"]]
            detail = "；".join(f"{c['name']}（{c['detail']}）" for c in failed)
            check(f"{label} / {case['case_id']}：{case['title']}", case["passed"], detail)

    acceptance = report["acceptance"]
    metrics = report["metrics"]
    check("跨用户泄漏为 0", acceptance["cross_user_leakage_zero"], str(metrics["on"]["leaks"]))
    check("错误记忆引用为 0",
          acceptance["wrong_memory_references_zero"], str(metrics["on"]["wrong_references"]))
    check("误写为 0", acceptance["miswrites_zero"], str(metrics["on"]["miswrites"]))
    check("单次注入不超过预算", acceptance["tokens_within_budget"],
          f"{metrics['on']['max_tokens']} / {metrics['token_budget']}")
    check("关闭一臂不读写长期记忆", acceptance["off_arm_touches_nothing"], str(metrics["off"]))
    check("覆盖收尾项要求的六类场景", acceptance["required_coverage"])
    check("开启一臂有跨会话命中", metrics["on"]["hits"] > 0, str(metrics["on"]["hits"]))

    again = memory_ab.run_evaluation()
    check("两次运行结果完全一致", _fingerprint(report) == _fingerprint(again))

    print()
    print(memory_ab.format_summary(report))
    if FAILURES:
        print()
        print(f"{len(FAILURES)} 项失败：")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
