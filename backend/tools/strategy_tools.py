"""策略对比/模拟工具。"""

import json
from pathlib import Path

from .registry import registry
from ..data import openf1_client
from ..config import TRACE_DIR


async def _load_actual_race_result(year: int, round_num: int) -> dict:
    """加载真实比赛结果（正赛排名）+ 每车手进站策略。

    数据源为 OpenF1（session_result + stints + pit），无需 F1TV 凭证，
    也不受 FastF1 的 500 calls/h 限流影响。详见 backend/data/openf1_client.py。
    """
    try:
        return await openf1_client.get_race_result(year, round_num)
    except Exception as e:  # noqa: BLE001
        return {"error": f"加载比赛结果失败 ({year} R{round_num}): {e}"}


async def _compare_prediction_vs_actual(trace_id: str) -> dict:
    """对比预测结果和实际比赛结果。"""
    trace_path = TRACE_DIR / f"{trace_id}.jsonl"
    if not trace_path.exists():
        return {"error": f"轨迹 {trace_id} 不存在"}

    lines = trace_path.read_text().strip().split("\n")
    if not lines:
        return {"error": "轨迹为空"}

    trace = json.loads(lines[-1])
    prediction = trace.get("final_prediction", {})
    actual = trace.get("actual_outcome", {})

    return {
        "trace_id": trace_id,
        "prediction": prediction,
        "actual": actual,
        "prediction_matches": prediction.get("predicted_position") == actual.get("actual_position"),
    }


TRACE_DIR.mkdir(parents=True, exist_ok=True)


registry.register(
    name="load_actual_race_result",
    description="加载一场已完成的F1比赛的正赛结果：各车手最终排名、车队、状态、积分。",
    func=_load_actual_race_result,
    parameters_schema={
        "type": "object",
        "properties": {
            "year": {"type": "integer", "description": "赛季年份"},
            "round_num": {"type": "integer", "description": "比赛轮次"},
        },
        "required": ["year", "round_num"],
    },
)

registry.register(
    name="compare_prediction_vs_actual",
    description="对比 Agent 的策略预测和实际比赛结果，分析差异原因。",
    func=_compare_prediction_vs_actual,
    parameters_schema={
        "type": "object",
        "properties": {
            "trace_id": {"type": "string", "description": "预测轨迹 ID"},
        },
        "required": ["trace_id"],
    },
)
