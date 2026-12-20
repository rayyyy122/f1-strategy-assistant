"""服务端事实核验（Phase 1 / M1-4f）。

比赛事实必须由服务端自己查权威工具来核验：客户端提交的证据一律不采信。
按属性找到对应工具与结果字段，比对说法与工具返回值；一致才产出证据与核对规则，
交给写入校验；工具查不到、说法与返回值不符、属性无法核验时都算核验失败，
由调用方保留原值或不写入。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..harness.time_context import current_season
from ..memory.evidence import build_evidence_record
from ..tools.circuit_tools import _get_circuit_profile, _get_historical_strategies
from ..tools.session_tools import _get_driver_form
from ..tools.team_driver_tools import _lookup_driver, _lookup_race, _lookup_team
from . import fact_fields

logger = logging.getLogger(__name__)


@dataclass
class VerifiedFact:
    """核验通过的事实：记录用的规范字段 + 证据 + 核对规则。"""

    entity: str
    attribute: str
    value: object
    scope: dict
    evidence: dict
    evidence_check: dict


# 属性 → (工具函数, 工具名, 结果里的值字段, 结果里标识实体的字段, 结果是否带 season)
_SPECS: dict[str, tuple] = {
    "round": (_lookup_race, "lookup_race", "round", "race_name", True),
    "race_name": (_lookup_race, "lookup_race", "race_name", "race_name", True),
    "circuit_name": (_lookup_race, "lookup_race", "circuit_name", "race_name", True),
    "country": (_lookup_race, "lookup_race", "country", "race_name", True),
    "date": (_lookup_race, "lookup_race", "date", "race_name", True),
    "team_name": (_lookup_team, "lookup_team", "team", "team", True),
    "drivers": (_lookup_team, "lookup_team", "drivers", "team", True),
    "driver_name": (_lookup_driver, "lookup_driver", "driver", "driver", True),
    "standings_position": (_get_driver_form, "get_driver_form", "position", "driver", False),
    "points": (_get_driver_form, "get_driver_form", "points", "driver", False),
    "wins": (_get_driver_form, "get_driver_form", "wins", "driver", False),
    "form_status": (_get_driver_form, "get_driver_form", "status", "driver", False),
    "length_km": (_get_circuit_profile, "get_circuit_profile", "length_km", "circuit_name", False),
    "corners": (_get_circuit_profile, "get_circuit_profile", "corners", "circuit_name", False),
    "drs_zones": (_get_circuit_profile, "get_circuit_profile", "drs_zones", "circuit_name", False),
    "overtaking_difficulty": (_get_circuit_profile, "get_circuit_profile",
                              "overtaking_difficulty", "circuit_name", False),
    "lap_record": (_get_circuit_profile, "get_circuit_profile", "lap_record", "circuit_name", False),
    "first_gp_year": (_get_circuit_profile, "get_circuit_profile", "first_gp_year",
                      "circuit_name", False),
    "locality": (_get_circuit_profile, "get_circuit_profile", "locality", "circuit_name", False),
    "typical_strategy": (_get_historical_strategies, "get_historical_strategies",
                         "typical_strategy", "resolved_key", False),
    "one_stop_pct": (_get_historical_strategies, "get_historical_strategies",
                     "one_stop_pct", "resolved_key", False),
    "two_stop_pct": (_get_historical_strategies, "get_historical_strategies",
                     "two_stop_pct", "resolved_key", False),
    "common_compounds": (_get_historical_strategies, "get_historical_strategies",
                         "common_compounds", "resolved_key", False),
    "avg_pit_window": (_get_historical_strategies, "get_historical_strategies",
                       "avg_pit_window", "resolved_key", False),
    "safety_car_probability": (_get_historical_strategies, "get_historical_strategies",
                               "safety_car_probability", "resolved_key", False),
    "pole_to_win_pct": (_get_historical_strategies, "get_historical_strategies",
                        "pole_to_win_pct", "resolved_key", False),
}


def _norm(text) -> str:
    return str(text if text is not None else "").strip().casefold()


def _params(tool_name: str, entity: str, scope: dict) -> dict:
    season = scope.get("season") or current_season()
    if tool_name == "lookup_race":
        return {"season": season, "query": entity}
    if tool_name == "lookup_team":
        return {"name": entity, "season": season}
    if tool_name == "lookup_driver":
        return {"name": entity, "season": season}
    if tool_name == "get_driver_form":
        return {"driver_name": entity, "year": season}
    return {"track_name": entity}


async def verify(entity: str, attribute: str, value, scope: dict | None = None):
    """核验一条事实说法，返回 (核验结果, 失败原因)。成功时原因为空串。"""
    canonical = fact_fields.resolve_attribute(attribute)
    if canonical is None or canonical not in _SPECS:
        return None, f"属性「{attribute}」无法由服务端核验"

    func, tool_name, value_field, entity_field, has_season = _SPECS[canonical]
    scope = dict(scope or {})
    entry = fact_fields.tool_entry(tool_name) or {}
    if not entry.get("scope_required", False) and scope:
        return None, f"工具 {tool_name} 的证据不支持声明适用范围，无法核验"
    params = _params(tool_name, entity, scope)
    if entry.get("scope_required", False) and not scope:
        season = params.get("season") or params.get("year")
        if season is None:
            return None, f"工具 {tool_name} 需要可核对的适用范围"
        scope = {"season": season}

    try:
        result = await func(**params)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"事实核验调用 {tool_name} 失败: {e}")
        return None, f"核验工具 {tool_name} 调用失败"

    if not isinstance(result, dict) or result.get("error") or result.get("found") is False:
        return None, f"核验工具 {tool_name} 没有查到这条记录"

    actual = result.get(value_field)
    if actual is None:
        return None, f"核验工具 {tool_name} 的结果里没有 {value_field}"
    if _norm(actual) != _norm(value):
        return None, f"核验未通过：工具返回 {actual!r}，与说法 {value!r} 不符"

    canonical_entity = result.get(entity_field)
    if not canonical_entity:
        return None, f"核验工具 {tool_name} 的结果里没有实体标识"

    evidence = build_evidence_record("memory_verifier", tool_name, params, result)
    check: dict = {
        "entity": {"path": entity_field, "equals": canonical_entity},
        "attribute": {"path": value_field},
        "value": {"path": value_field, "equals": actual},
        "scope": [],
    }
    verified_scope: dict = {}
    for key in scope:
        if key == "season" and has_season and result.get("season") is not None:
            check["scope"].append({"key": "season", "path": "season", "equals": result["season"]})
            verified_scope["season"] = result["season"]
        elif key == "season" and tool_name == "get_driver_form":
            check["scope"].append({"key": "season", "path": "year", "equals": params["year"],
                                   "from": "params"})
            verified_scope["season"] = params["year"]
        elif key == "round" and tool_name == "lookup_race" and result.get("round") is not None:
            check["scope"].append({"key": "round", "path": "round", "equals": result["round"]})
            verified_scope["round"] = result["round"]
        else:
            return None, f"适用范围 {key} 无法用工具 {tool_name} 的证据核对"

    if entry.get("scope_required", False) and not verified_scope:
        return None, f"工具 {tool_name} 需要可核对的适用范围"

    return VerifiedFact(
        entity=str(canonical_entity),
        attribute=canonical,
        value=actual,
        scope=verified_scope,
        evidence=evidence,
        evidence_check=check,
    ), ""
