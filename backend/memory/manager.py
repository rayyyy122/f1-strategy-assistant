"""三层记忆管理器。"""

import json
from typing import Any
from dataclasses import dataclass, field

from ..models.schemas import RaceContextOutput, TireStrategyOutput, CompetitorOutput, SynthesisOutput


@dataclass
class WorkingMemory:
    """工作记忆——当前分析会话的结构化中间结果。"""
    session_id: str = ""
    intent: dict = field(default_factory=dict)
    race_data: dict = field(default_factory=dict)
    agent_outputs: dict[str, Any] = field(default_factory=dict)
    final_strategy: dict | None = None

    def confirmed_race(self) -> dict | None:
        """上一轮已确认的比赛上下文；season 与 round 都确定时才返回。"""
        intent = self.intent or {}
        season = intent.get("season")
        round_num = intent.get("round")
        if not season or not round_num:
            return None
        try:
            season, round_num = int(season), int(round_num)
        except (TypeError, ValueError):
            return None
        return {
            "season": season,
            "round": round_num,
            "race_name": intent.get("race_name"),
            "team": intent.get("team"),
            "driver": intent.get("driver"),
        }

    def clear_analysis(self):
        """清掉上一站的分析结果，保留已确认的比赛上下文（intent）。"""
        self.agent_outputs.clear()
        self.race_data = {}
        self.final_strategy = None

    def set_agent_output(self, agent_name: str, output: Any):
        self.agent_outputs[agent_name] = output

    def get_agent_outputs(self) -> dict[str, Any]:
        return dict(self.agent_outputs)

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "intent": self.intent,
            "race_data": self.race_data,
            "agent_outputs": {k: (v.data if hasattr(v, "data") else v) for k, v in self.agent_outputs.items()},
            "final_strategy": self.final_strategy,
        }


class MemoryManager:
    """统一记忆管理接口。

    对话历史只有一条读取路径：请求里的 history（前端按会话消息构造）。
    本类不再保存历史副本，避免与请求历史重复拼接；会话的落盘由
    session_store 负责，只写不改。

    三种回合的生命周期：
    - 新分析 start_new_analysis()：上一站的分析结果全部作废，重新跑。
    - 追问   start_follow_up()：保留上一轮已确认的比赛与分析结果。
    - 重启恢复：进程内工作记忆为空时，由编排器依据请求历史恢复"已确认的比赛"，
      但不恢复分析结果 —— 没有结构化结果就如实说明，不虚构。
    """

    def __init__(self):
        self.working = WorkingMemory()
        self.turn: str = "new"

    def new_session(self, session_id: str):
        """开始新会话。"""
        self.working = WorkingMemory(session_id=session_id)
        self.turn = "new"

    def has_analysis(self) -> bool:
        """是否还留着上一轮的结构化分析结果（进程内状态，重启后为空）。"""
        return bool(self.working.agent_outputs)

    def start_new_analysis(self):
        """开始一轮新的完整分析——上一轮的分析结果作废。"""
        self.working.clear_analysis()
        self.turn = "new_analysis"

    def start_follow_up(self):
        """开始追问——保留上一轮已确认的比赛与分析结果。"""
        self.turn = "follow_up"

    def get_confirmed_race(self) -> dict | None:
        """上一轮已确认的比赛（season + round），没有则 None。"""
        return self.working.confirmed_race()

    def set_confirmed_race(self, season: int, round_num: int, race_name: str | None = None):
        """记录已确认的比赛上下文（重启恢复时也走这里）。"""
        intent = dict(self.working.intent or {})
        intent["season"] = int(season)
        intent["round"] = int(round_num)
        if race_name:
            intent["race_name"] = race_name
        self.working.intent = intent

    def clear_analysis(self):
        """切站时清除上一站的分析结果。"""
        self.working.clear_analysis()