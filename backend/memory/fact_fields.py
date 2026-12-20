"""比赛事实的属性词表（M1-2b）：工具 → 属性 → 允许使用的证据字段。

为什么需要它：evidence_check 只能核对「调用方声明的路径与值和证据一致」，
如果属性只是自由文本标签，调用方就能把「积分」挂到赛历的 round 字段上，
只要值对得上就能写进去。这里把属性收成受控词表，并按工具登记每个属性
允许使用哪些证据字段，从根上堵住这类错配。

字段路径支持通配：`*` 匹配任意一段（列表下标、赛事代码等），
`**` 匹配一段或多段。
"""

from __future__ import annotations

import re

# 中文/英文标签 → 规范属性键。歧义的标签（如「名次」）故意不收，命中即拒绝。
ATTRIBUTE_ALIASES: dict[str, str] = {
    "round": "round", "轮次": "round", "第几站": "round", "站次": "round",
    "race_name": "race_name", "赛事名": "race_name", "比赛名称": "race_name",
    "circuit_name": "circuit_name", "赛道名": "circuit_name",
    "country": "country", "国家": "country",
    "date": "date", "日期": "date", "比赛日期": "date",
    "team_name": "team_name", "team": "team_name", "车队": "team_name", "车队名": "team_name",
    "driver_name": "driver_name", "driver": "driver_name", "车手": "driver_name", "车手名": "driver_name",
    "drivers": "drivers", "阵容": "drivers", "车手阵容": "drivers",
    "grid_position": "grid_position", "排位名次": "grid_position", "排位": "grid_position",
    "发车位": "grid_position",
    "q3_time": "q3_time", "排位圈速": "q3_time",
    "gap_to_pole": "gap_to_pole", "与杆位差距": "gap_to_pole",
    "standings_position": "standings_position", "积分榜名次": "standings_position",
    "points": "points", "积分": "points", "车手积分": "points",
    "wins": "wins", "胜场": "wins",
    "form_status": "form_status", "状态评估": "form_status",
    "race_position": "race_position", "正赛名次": "race_position", "完赛名次": "race_position",
    "race_status": "race_status", "完赛状态": "race_status",
    "grid": "grid", "发车格": "grid",
    "laps_completed": "laps_completed", "完成圈数": "laps_completed",
    "gap_to_leader": "gap_to_leader", "与领先者差距": "gap_to_leader",
    "stops": "stops", "进站次数": "stops",
    "pit_laps": "pit_laps", "进站圈": "pit_laps",
    "locality": "locality", "所在地": "locality",
    "length_km": "length_km", "赛道长度": "length_km",
    "corners": "corners", "弯道数": "corners",
    "drs_zones": "drs_zones", "drs区数量": "drs_zones",
    "overtaking_difficulty": "overtaking_difficulty", "超车难度": "overtaking_difficulty",
    "lap_record": "lap_record", "单圈记录": "lap_record",
    "first_gp_year": "first_gp_year", "首办年份": "first_gp_year",
    "typical_strategy": "typical_strategy", "典型策略": "typical_strategy",
    "one_stop_pct": "one_stop_pct", "一停比例": "one_stop_pct",
    "two_stop_pct": "two_stop_pct", "二停比例": "two_stop_pct",
    "common_compounds": "common_compounds", "常见配方": "common_compounds",
    "avg_pit_window": "avg_pit_window", "平均进站窗口": "avg_pit_window",
    "safety_car_probability": "safety_car_probability", "安全车概率": "safety_car_probability",
    "pole_to_win_pct": "pole_to_win_pct", "杆位夺冠率": "pole_to_win_pct",
}

# 工具 → 属性与允许使用的证据字段。
# attributes：规范属性键 → 允许的证据字段路径（只允许取自 result）
# entity：实体允许核对的证据字段（只允许取自 result）
# scope：适用范围允许核对的 (来源, 路径)，来源是 result 或 params
# scope_required：False 表示该工具的证据不支持声明适用范围，scope 必须为空
TOOL_FACT_FIELDS: dict[str, dict] = {
    "lookup_race": {
        "attributes": {
            "round": ("round",),
            "race_name": ("race_name",),
            "circuit_name": ("circuit_name",),
            "country": ("country",),
            "date": ("date",),
        },
        "entity": ("race_name", "circuit_name", "country"),
        "scope": (("result", "season"), ("result", "round"), ("result", "date")),
        "scope_required": True,
    },
    "lookup_team": {
        "attributes": {"team_name": ("team",), "drivers": ("drivers",)},
        "entity": ("team",),
        "scope": (("result", "season"),),
        "scope_required": True,
    },
    "lookup_driver": {
        "attributes": {"driver_name": ("driver",), "team_name": ("team",)},
        "entity": ("driver",),
        "scope": (("result", "season"),),
        "scope_required": True,
    },
    "list_season_teams": {
        "attributes": {"team_name": ("teams.*.value", "teams.*.label")},
        "entity": ("teams.*.value", "teams.*.label"),
        "scope": (("result", "season"),),
        "scope_required": True,
    },
    "get_qualifying_results": {
        "attributes": {
            "grid_position": ("*.position",),
            "q3_time": ("*.q3_time",),
            "gap_to_pole": ("*.gap_to_pole",),
            "driver_name": ("*.driver",),
            "team_name": ("*.team",),
        },
        "entity": ("*.driver", "*.team"),
        "scope": (("params", "year"), ("params", "round_num")),
        "scope_required": True,
    },
    "get_driver_form": {
        "attributes": {
            "standings_position": ("position",),
            "points": ("points",),
            "wins": ("wins",),
            "team_name": ("team",),
            "form_status": ("status",),
        },
        "entity": ("driver",),
        "scope": (("params", "year"),),
        "scope_required": True,
    },
    "load_actual_race_result": {
        "attributes": {
            "race_position": ("results.*.position",),
            "race_status": ("results.*.status",),
            "points": ("results.*.points",),
            "grid": ("results.*.grid",),
            "laps_completed": ("results.*.laps_completed",),
            "gap_to_leader": ("results.*.gap_to_leader",),
            "stops": ("strategies.*.stops",),
            "pit_laps": ("strategies.*.pit_laps",),
        },
        "entity": ("results.*.driver", "results.*.driver_code", "results.*.team"),
        "scope": (("result", "year"), ("result", "round"),
                  ("params", "year"), ("params", "round_num")),
        "scope_required": True,
    },
    "get_circuit_profile": {
        "attributes": {
            "circuit_name": ("circuit_name",),
            "locality": ("locality",),
            "country": ("country",),
            "length_km": ("length_km",),
            "corners": ("corners",),
            "drs_zones": ("drs_zones",),
            "overtaking_difficulty": ("overtaking_difficulty",),
            "lap_record": ("lap_record",),
            "first_gp_year": ("first_gp_year",),
        },
        "entity": ("circuit_name", "locality", "country", "resolved_key"),
        "scope": (),
        "scope_required": False,
    },
    "get_historical_strategies": {
        "attributes": {
            "typical_strategy": ("typical_strategy",),
            "one_stop_pct": ("one_stop_pct",),
            "two_stop_pct": ("two_stop_pct",),
            "common_compounds": ("common_compounds",),
            "avg_pit_window": ("avg_pit_window",),
            "safety_car_probability": ("safety_car_probability",),
            "pole_to_win_pct": ("pole_to_win_pct",),
        },
        "entity": ("resolved_key",),
        "scope": (),
        "scope_required": False,
    },
}

# 已知但故意不登记的工具：它们的证据没法逐项核对实体，写进来就是没核实过的事实。
UNREGISTERED_TOOLS: dict[str, str] = {
    "get_weather_forecast": "结果里只有气温、湿度等数值，没有可核对的实体标识",
    "get_practice_longruns": "车手只出现在结果的键名里，按路径取值核对不到实体",
}


def _norm_key(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def resolve_attribute(attribute) -> str | None:
    """把属性标签解析成规范键；歧义或未知标签返回 None。"""
    return ATTRIBUTE_ALIASES.get(_norm_key(attribute))


def _segments(path) -> list[str]:
    if isinstance(path, (list, tuple)):
        return [str(p) for p in path]
    return [p for p in str(path).split(".") if p != ""]


def _match(segments: list[str], patterns: list[str]) -> bool:
    if not patterns:
        return not segments
    head = patterns[0]
    if head == "**":
        for i in range(1, len(segments) + 1):
            if _match(segments[i:], patterns[1:]):
                return True
        return False
    if not segments:
        return False
    if head == "*" or head == segments[0]:
        return _match(segments[1:], patterns[1:])
    return False


def path_matches(path, patterns) -> bool:
    """路径是否落在允许的字段模式里。"""
    segments = _segments(path)
    return any(_match(segments, _segments(p)) for p in patterns)


def tool_entry(tool: str) -> dict | None:
    return TOOL_FACT_FIELDS.get(tool)
