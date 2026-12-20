"""RL 轨迹存储 — JSONL 格式。"""

import json
import uuid
from datetime import datetime
from pathlib import Path

from ..config import TRACE_DIR


def save_trace(
    mode: str,
    season: int | None,
    round_num: int | None,
    prompt: str,
    state: dict,
    agent_outputs: dict[str, dict],
    final_prediction: dict,
    trace_id: str | None = None,
    evidence: list[dict] | None = None,
    owner_id: str | None = None,
) -> str:
    """保存一条完整的规划轨迹。

    owner_id：生成这条预测的请求者（X-Client-Id）。为空表示无归属轨迹
    （评测脚本生成或历史遗留），不得当作任何人的个人预测使用。

    Returns:
        trace_id
    """
    TRACE_DIR.mkdir(parents=True, exist_ok=True)

    if trace_id is None:
        trace_id = f"{season or 'general'}_R{round_num or 'X'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

    record = {
        "trace_id": trace_id,
        "owner_id": (owner_id or None),
        "timestamp": datetime.now().isoformat(),
        "mode": mode,
        "season": season,
        "round": round_num,
        "prompt": prompt,
        "state": state,
        "agent_outputs": agent_outputs,
        "final_prediction": final_prediction,
        # 工具证据：工具名 / 来源 / 调用时间 / 入参 / 结构化结果。
        # 旧轨迹没有这个字段，评估端按「无法核验」处理。
        "evidence": evidence or [],
        "actual_outcome": None,
        "reward": None,
    }

    filepath = TRACE_DIR / f"{trace_id}.jsonl"
    with open(filepath, "w") as f:
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    return trace_id


def load_trace(trace_id: str) -> dict | None:
    """加载指定轨迹。"""
    filepath = TRACE_DIR / f"{trace_id}.jsonl"
    if not filepath.exists():
        return None
    lines = filepath.read_text().strip().split("\n")
    return json.loads(lines[-1]) if lines else None


def load_trace_for_owner(trace_id: str, owner_id: str | None) -> dict | None:
    """按归属加载个人轨迹。归属不符（含无归属的评测/旧轨迹）一律返回 None。"""
    owner = (owner_id or "").strip()
    if not owner:
        return None
    record = load_trace(trace_id)
    if record is None or (record.get("owner_id") or None) != owner:
        return None
    return record


def backfill_outcome(trace_id: str, actual_outcome: dict, reward: float, owner_id: str | None) -> bool:
    """赛后回填实际结果和奖励，只回填归属相符的轨迹。

    owner_id 必填：请求路径传请求者归属，只回填本人的轨迹；内部脚本传 None，
    只回填无归属的评测/旧轨迹。归属不符时不写盘并返回 False。
    """
    filepath = TRACE_DIR / f"{trace_id}.jsonl"
    if not filepath.exists():
        raise FileNotFoundError(f"轨迹 {trace_id} 不存在")

    with open(filepath, "r") as f:
        record = json.loads(f.readlines()[-1])

    if (record.get("owner_id") or None) != (owner_id or None):
        return False

    record["actual_outcome"] = actual_outcome
    record["reward"] = reward
    record["backfilled_at"] = datetime.now().isoformat()

    with open(filepath, "w") as f:
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    return True


def list_traces(season: int | None = None) -> list[dict]:
    """列出所有轨迹（可按赛季过滤）。内部与评测工具用，不做归属过滤。

    对外接口请用 list_traces_for_owner，只返回请求者本人的轨迹。
    """
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    traces = []
    for filepath in sorted(TRACE_DIR.glob("*.jsonl")):
        try:
            lines = filepath.read_text().strip().split("\n")
            trace = json.loads(lines[-1])
            if season is None or trace.get("season") == season:
                traces.append({
                    "trace_id": trace["trace_id"],
                    "owner_id": trace.get("owner_id"),
                    "mode": trace["mode"],
                    "season": trace.get("season"),
                    "round": trace.get("round"),
                    "timestamp": trace.get("timestamp"),
                    "reward": trace.get("reward"),
                })
        except Exception:
            continue
    return traces


def list_traces_for_owner(owner_id: str | None, season: int | None = None) -> list[dict]:
    """列出某位用户的个人轨迹。归属不明时返回空，绝不返回别人的或无归属的轨迹。"""
    owner = (owner_id or "").strip()
    if not owner:
        return []
    return [t for t in list_traces(season) if (t.get("owner_id") or None) == owner]


def compute_accuracy(season: int | None = None, *, owner_id: str | None = None) -> dict:
    """统计预测准确率。owner_id 传入时只统计该用户的个人轨迹。"""
    traces = list_traces(season) if owner_id is None else list_traces_for_owner(owner_id, season)
    if not traces:
        return {"total": 0}

    with_actual = [t for t in traces if t["reward"] is not None]
    if not with_actual:
        return {"total": len(traces), "backfilled": 0}

    correct = sum(1 for t in with_actual if t["reward"] is not None and t["reward"] > 0)
    total_reward = sum(t["reward"] for t in with_actual if t["reward"] is not None)

    return {
        "total_traces": len(traces),
        "backfilled": len(with_actual),
        "correct_predictions": correct,
        "accuracy": round(correct / len(with_actual), 3) if with_actual else 0,
        "avg_reward": round(total_reward / len(with_actual), 3) if with_actual else 0,
    }