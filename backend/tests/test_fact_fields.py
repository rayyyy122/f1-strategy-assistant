"""M1-2b 回归测试：事实属性与证据字段的对应关系（属性词表）。

无第三方测试依赖，直接运行：
    PYTHONPATH=$PWD python backend/tests/test_fact_fields.py
"""

import os
import sys
import tempfile
from pathlib import Path

from backend.memory import fact_fields
from backend.memory import long_term_store as store
from backend.memory import write_guard as guard

FAILURES: list[str] = []

ALICE = "client_alice"
USER = store.SOURCE_USER_EXPLICIT
ACTIVE = store.STATUS_ACTIVE


def check(name: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} {detail}".strip())
        print(f"  FAIL  {name} {detail}".strip())


def submit(owner, entity, attribute, value, utterance, **kwargs):
    kwargs.setdefault("source", USER)
    return guard.submit_correction(owner, entity, attribute, value, utterance, **kwargs)


def fact(owner, entity, attribute, value, evidence, evidence_check, scope=None):
    return submit(owner, entity, attribute, value, "2026 摩纳哥是第 6 站",
                  kind=store.KIND_FACT, scope=scope, evidence=evidence,
                  evidence_check=evidence_check)


def race_evidence(round_value=6, called_at="2026-12-18T10:00:00"):
    return {
        "tool": "lookup_race", "source": "Jolpica 赛历", "called_at": called_at,
        "params": {"season": 2026, "query": "摩纳哥"},
        "result": {
            "found": True, "input": "摩纳哥", "season": 2026, "round": round_value,
            "race_name": "Monaco Grand Prix", "circuit_name": "Circuit de Monaco",
            "country": "Monaco", "date": "2026-06-07",
        },
    }


def race_check(attribute_path="round", value=6, entity_path="race_name", scope=None):
    scope = {"season": 2026} if scope is None else scope
    return {
        "entity": {"path": entity_path, "equals": "Monaco Grand Prix"},
        "attribute": {"path": attribute_path},
        "value": {"path": attribute_path, "equals": value},
        "scope": [{"key": k, "path": k, "equals": v} for k, v in scope.items()],
    }


# ---- 1. 词表自身：完整性与防漂移 ----

def test_registry_integrity():
    print("test_registry_integrity")
    for tool in sorted(guard.VERIFIABLE_TOOLS):
        known = tool in fact_fields.TOOL_FACT_FIELDS or tool in fact_fields.UNREGISTERED_TOOLS
        check(f"工具 {tool} 已登记或已说明不登记", known)

    registered = set(fact_fields.TOOL_FACT_FIELDS)
    check("没有既登记又标为不登记的工具",
          not (registered & set(fact_fields.UNREGISTERED_TOOLS)))

    alias_targets = set(fact_fields.ATTRIBUTE_ALIASES.values())
    known_attributes = {key for entry in fact_fields.TOOL_FACT_FIELDS.values()
                        for key in entry["attributes"]}
    unknown = alias_targets - known_attributes
    check("别名都指向已登记的规范键", not unknown, str(sorted(unknown)))

    for tool, entry in fact_fields.TOOL_FACT_FIELDS.items():
        check(f"{tool} 的属性字段模式非空",
              all(patterns for patterns in entry["attributes"].values()))
        check(f"{tool} 的实体字段模式非空", bool(entry["entity"]))
        if entry["scope_required"]:
            check(f"{tool} 的适用范围模式非空", bool(entry["scope"]))


# ---- 2. 路径通配 ----

def test_path_matching():
    print("test_path_matching")
    cases = [
        ("round", ("round",), True),
        ("0.position", ("*.position",), True),
        ("teams.0.value", ("teams.*.value",), True),
        ("results.3.driver", ("results.*.driver",), True),
        ("round", ("race_name",), False),
        ("a.b.c", ("**.c",), True),
        ("c", ("**.c",), False),
        ("races.0.round", ("round",), False),
    ]
    for path, patterns, expected in cases:
        check(f"路径 {path} 匹配 {patterns} = {expected}",
              fact_fields.path_matches(path, patterns) is expected)


# ---- 3. 别名解析 ----

def test_attribute_aliases():
    print("test_attribute_aliases")
    check("中文标签解析", fact_fields.resolve_attribute("轮次") == "round")
    check("规范键解析", fact_fields.resolve_attribute("round") == "round")
    check("大小写与空白归一", fact_fields.resolve_attribute("  ROUND ") == "round")
    check("歧义标签不收", fact_fields.resolve_attribute("名次") is None)
    check("未知标签不收", fact_fields.resolve_attribute("随便什么") is None)


# ---- 4. 文档正反例：同一份赛历证据 ----

def test_round_yes_points_no():
    print("test_round_yes_points_no")
    evidence = race_evidence(6)
    ok = fact(ALICE, "Monaco Grand Prix", "轮次", 6, evidence, race_check("round", 6),
              scope={"season": 2026})
    check("轮次为 6 可以写入", ok.accepted and ok.status == ACTIVE, ok.reason)

    wrong = fact(ALICE, "Monaco Grand Prix", "积分", 6, evidence, race_check("round", 6),
                 scope={"season": 2026})
    check("积分为 6 被拒绝", wrong.rejected and wrong.record is None, wrong.reason)
    check("拒绝理由指出属性未登记", "未在工具 lookup_race 下登记" in wrong.reason, wrong.reason)
    check("拒绝时保留原有有效记录",
          [(r["attribute"], r["value"], r["status"]) for r in store.list_injectable(ALICE)]
          == [("round", "6", ACTIVE)])


# ---- 5. 字段与属性错配 ----

def test_field_binding():
    print("test_field_binding")
    evidence = race_evidence(6)

    ambiguous = fact(ALICE, "Monaco Grand Prix", "名次", 6, evidence, race_check("round", 6),
                     scope={"season": 2026})
    check("歧义属性被拒绝", ambiguous.rejected and "属性词表" in ambiguous.reason, ambiguous.reason)

    wrong_field = fact(ALICE, "Monaco Grand Prix", "轮次", "Circuit de Monaco", evidence,
                       race_check("circuit_name", "Circuit de Monaco"), scope={"season": 2026})
    check("属性用了不允许的字段被拒绝",
          wrong_field.rejected and "只允许使用证据字段 round" in wrong_field.reason, wrong_field.reason)

    wrong_entity_field = fact(ALICE, "Monaco Grand Prix", "轮次", 6, evidence,
                              race_check("round", 6, entity_path="round"), scope={"season": 2026})
    check("实体用了不允许的字段被拒绝",
          wrong_entity_field.rejected and "实体只能核对" in wrong_entity_field.reason,
          wrong_entity_field.reason)

    wrong_scope_field = fact(
        ALICE, "Monaco Grand Prix", "轮次", 6, evidence,
        {
            "entity": {"path": "race_name", "equals": "Monaco Grand Prix"},
            "attribute": {"path": "round"},
            "value": {"path": "round", "equals": 6},
            "scope": [{"key": "season", "path": "circuit_name", "equals": "Circuit de Monaco"}],
        },
        scope={"season": "Circuit de Monaco"},
    )
    check("适用范围用了不允许的字段被拒绝",
          wrong_scope_field.rejected and "适用范围只能核对" in wrong_scope_field.reason,
          wrong_scope_field.reason)

    check("什么都没写", store.list_memories(ALICE) == [])


# ---- 6. 列表型工具与 params 来源的适用范围 ----

def test_list_tools_and_params_scope():
    print("test_list_tools_and_params_scope")
    qualifying = {
        "tool": "get_qualifying_results", "source": "Jolpica 排位赛结果",
        "called_at": "2026-12-18T10:00:00",
        "params": {"year": 2026, "round_num": 6},
        "result": [
            {"position": 1, "driver": "Andrea Kimi Antonelli", "team": "Mercedes",
             "q3_time": "1:12.051", "gap_to_pole": 0},
            {"position": 4, "driver": "Charles Leclerc", "team": "Ferrari",
             "q3_time": "1:12.300", "gap_to_pole": 0.249},
        ],
    }
    ok = fact(
        ALICE, "Charles Leclerc", "排位名次", 4, qualifying,
        {
            "entity": {"path": "1.driver", "equals": "Charles Leclerc"},
            "attribute": {"path": "1.position"},
            "value": {"path": "1.position", "equals": 4},
            "scope": [{"key": "season", "path": "year", "equals": 2026, "from": "params"},
                      {"key": "round", "path": "round_num", "equals": 6, "from": "params"}],
        },
        scope={"season": 2026, "round": 6},
    )
    check("列表结果 + params 场次可以通过", ok.accepted and ok.status == ACTIVE, ok.reason)

    wrong_scope_source = fact(
        ALICE, "Charles Leclerc", "排位名次", 4, qualifying,
        {
            "entity": {"path": "1.driver", "equals": "Charles Leclerc"},
            "attribute": {"path": "1.position"},
            "value": {"path": "1.position", "equals": 4},
            "scope": [{"key": "season", "path": "1.position", "equals": 4}],
        },
        scope={"season": 4},
    )
    check("场次不能从结果里的无关字段核对",
          wrong_scope_source.rejected and "适用范围只能核对" in wrong_scope_source.reason,
          wrong_scope_source.reason)

    teams = {
        "tool": "list_season_teams", "source": "Jolpica 赛季阵容",
        "called_at": "2026-12-18T10:00:00", "params": {"season": 2026},
        "result": {"found": True, "season": 2026, "source": "local",
                   "teams": [{"value": "Red Bull Racing", "label": "Red Bull Racing"}]},
    }
    team_ok = fact(
        ALICE, "Red Bull Racing", "车队", "Red Bull Racing", teams,
        {
            "entity": {"path": "teams.0.value", "equals": "Red Bull Racing"},
            "attribute": {"path": "teams.0.value"},
            "value": {"path": "teams.0.value", "equals": "Red Bull Racing"},
            "scope": [{"key": "season", "path": "season", "equals": 2026}],
        },
        scope={"season": 2026},
    )
    check("list_season_teams 通配路径可以通过", team_ok.accepted, team_ok.reason)

    race_result = {
        "tool": "load_actual_race_result", "source": "OpenF1 / Jolpica 正赛结果",
        "called_at": "2026-12-18T10:00:00", "params": {"year": 2026, "round_num": 6},
        "result": {
            "year": 2026, "round": 6, "source": "openf1",
            "results": [{"driver": "Charles Leclerc", "driver_code": "LEC", "team": "Ferrari",
                         "position": 3, "status": "Finished", "points": 15, "grid": 4,
                         "laps_completed": 78, "gap_to_leader": 12.4}],
            "strategies": {"LEC": {"stops": 1, "strategy": "一停",
                                   "compounds": ["MEDIUM", "HARD"], "pit_laps": [23]}},
        },
    }
    result_ok = fact(
        ALICE, "Charles Leclerc", "正赛名次", 3, race_result,
        {
            "entity": {"path": "results.0.driver", "equals": "Charles Leclerc"},
            "attribute": {"path": "results.0.position"},
            "value": {"path": "results.0.position", "equals": 3},
            "scope": [{"key": "season", "path": "year", "equals": 2026},
                      {"key": "round", "path": "round", "equals": 6}],
        },
        scope={"season": 2026, "round": 6},
    )
    check("正赛结果的通配路径可以通过", result_ok.accepted, result_ok.reason)


# ---- 7. 不支持声明适用范围的工具 ----

def test_tools_without_scope():
    print("test_tools_without_scope")
    circuit = {
        "tool": "get_circuit_profile", "source": "本地赛道知识库",
        "called_at": "2026-12-18T10:00:00", "params": {"track_name": "摩纳哥"},
        "result": {"circuit_name": "Circuit de Monaco", "locality": "Monte Carlo",
                   "country": "Monaco", "length_km": 3.337, "corners": 19, "drs_zones": 1,
                   "overtaking_difficulty": "极难", "found": True, "resolved_key": "monaco"},
    }
    check_spec = {
        "entity": {"path": "circuit_name", "equals": "Circuit de Monaco"},
        "attribute": {"path": "length_km"},
        "value": {"path": "length_km", "equals": 3.337},
        "scope": [],
    }
    ok = fact(ALICE, "Circuit de Monaco", "赛道长度", 3.337, circuit, check_spec, scope={})
    check("赛道事实不声明范围可以写入", ok.accepted and ok.status == ACTIVE, ok.reason)

    with_scope = fact(ALICE, "Circuit de Monaco", "弯道数", 19, circuit,
                      {**check_spec, "attribute": {"path": "corners"},
                       "value": {"path": "corners", "equals": 19},
                       "scope": [{"key": "season", "path": "country", "equals": "Monaco"}]},
                      scope={"season": "Monaco"})
    check("赛道事实声明范围被拒绝",
          with_scope.rejected and "不支持声明适用范围" in with_scope.reason, with_scope.reason)


# ---- 8. 无法核对实体的工具 ----

def test_unregistered_tools():
    print("test_unregistered_tools")
    weather = {
        "tool": "get_weather_forecast", "source": "OpenF1 练习赛天气测量",
        "called_at": "2026-12-18T10:00:00", "params": {"year": 2026, "round_num": 6},
        "result": {"source": "基于 FP1, FP2 的实际天气数据（OpenF1）", "air_temp_c": 23.3,
                   "track_temp_c": 30.9, "humidity_pct": 60, "rainfall_detected": True,
                   "wind_speed_kmh": 3.7},
    }
    check_spec = {
        "entity": {"path": "source", "equals": "基于 FP1, FP2 的实际天气数据（OpenF1）"},
        "attribute": {"path": "air_temp_c"},
        "value": {"path": "air_temp_c", "equals": 23.3},
        "scope": [{"key": "season", "path": "year", "equals": 2026, "from": "params"}],
    }
    d = fact(ALICE, "2026 摩纳哥", "气温", 23.3, weather, check_spec, scope={"season": 2026})
    check("天气证据被拒绝", d.rejected and "不能作为比赛事实依据" in d.reason, d.reason)
    check("拒绝理由说明原因", "没有可核对的实体标识" in d.reason, d.reason)

    longruns = {
        "tool": "get_practice_longruns", "source": "OpenF1 练习赛圈速",
        "called_at": "2026-12-18T10:00:00", "params": {"year": 2026, "round_num": 6},
        "result": {"FP2": {"LEC": [{"compound": "MEDIUM", "laps": 8, "avg_time": 74.2,
                                    "degradation_rate": 0.064}]}},
    }
    d2 = fact(
        ALICE, "LEC", "退化率", 0.064, longruns,
        {
            "entity": {"path": "FP2.LEC.0.compound", "equals": "MEDIUM"},
            "attribute": {"path": "FP2.LEC.0.degradation_rate"},
            "value": {"path": "FP2.LEC.0.degradation_rate", "equals": 0.064},
            "scope": [{"key": "season", "path": "year", "equals": 2026, "from": "params"}],
        },
        scope={"season": 2026},
    )
    check("练习赛长距离证据被拒绝", d2.rejected and "键名" in d2.reason, d2.reason)
    check("什么都没写", store.list_memories(ALICE) == [])


# ---- 9. 偏好不受属性词表约束 ----

def test_preference_unaffected():
    print("test_preference_unaffected")
    d = submit(ALICE, "红牛", "指代", "Red Bull Racing", "我说的红牛是 Red Bull Racing")
    check("偏好不需要证据也不受词表约束", d.accepted and d.kind == store.KIND_PREFERENCE, d.reason)


# ---- 10. M1-2c：列表证据必须来自同一条记录 ----

def test_same_list_record():
    print("test_same_list_record")
    qualifying = {
        "tool": "get_qualifying_results", "source": "Jolpica 排位赛结果",
        "called_at": "2026-12-18T10:00:00",
        "params": {"year": 2026, "round_num": 6},
        "result": [
            {"position": 1, "driver": "Charles Leclerc", "team": "Ferrari",
             "q3_time": "1:12.051", "gap_to_pole": 0},
            {"position": 2, "driver": "Lando Norris", "team": "McLaren",
             "q3_time": "1:12.180", "gap_to_pole": 0.129},
        ],
    }
    scope_spec = [
        {"key": "season", "path": "year", "equals": 2026, "from": "params"},
        {"key": "round", "path": "round_num", "equals": 6, "from": "params"},
    ]
    scope = {"season": 2026, "round": 6}

    ok = fact(ALICE, "Charles Leclerc", "排位名次", 1, qualifying,
              {"entity": {"path": "0.driver", "equals": "Charles Leclerc"},
               "attribute": {"path": "0.position"},
               "value": {"path": "0.position", "equals": 1},
               "scope": scope_spec},
              scope=scope)
    check("同一列表项可以写入", ok.accepted and ok.status == ACTIVE, ok.reason)

    crossed = fact(ALICE, "Charles Leclerc", "排位名次", 2, qualifying,
                   {"entity": {"path": "0.driver", "equals": "Charles Leclerc"},
                    "attribute": {"path": "1.position"},
                    "value": {"path": "1.position", "equals": 2},
                    "scope": scope_spec},
                   scope=scope)
    check("跨列表项被拒绝", crossed.rejected and crossed.record is None, crossed.reason)
    check("拒绝理由指出索引不一致", "相同索引" in crossed.reason, crossed.reason)
    check("拒绝时保留原有有效记录",
          [(r["entity"], r["value"]) for r in store.list_injectable(ALICE)]
          == [("Charles Leclerc", "1")])


# ---- 11. M1-2d：事实属性统一用规范键 ----

def test_attribute_alias_unification():
    print("test_attribute_alias_unification")
    evidence6 = race_evidence(6, "2026-12-18T10:00:00")
    first = fact(ALICE, "Monaco Grand Prix", "轮次", 6, evidence6, race_check("round", 6),
                 scope={"season": 2026})
    check("写入后存的是规范键", first.record["attribute"] == "round", str(first.record["attribute"]))

    for alias in ("round", "第几站", "站次"):
        same = fact(ALICE, "Monaco Grand Prix", alias, 6, evidence6, race_check("round", 6),
                    scope={"season": 2026})
        check(f"别名 {alias} 视为同一条", same.record["id"] == first.record["id"], same.reason)
    check("只保留一条有效记录", len(store.list_injectable(ALICE)) == 1)

    newer = fact(ALICE, "Monaco Grand Prix", "第几站", 8, race_evidence(8, "2026-12-18T11:00:00"),
                 race_check("round", 8), scope={"season": 2026})
    check("同属性不同值按证据更新",
          newer.status == ACTIVE and newer.superseded == [first.record["id"]], newer.reason)
    check("两个值不同时注入", [r["value"] for r in store.list_injectable(ALICE)] == ["8"])


def test_legacy_alias_records():
    print("test_legacy_alias_records")
    legacy = store.add_memory(
        ALICE, "Monaco Grand Prix", 6, kind=store.KIND_FACT, status=ACTIVE, source=USER,
        attribute="第几站", scope={"season": 2026}, evidence=race_evidence(6),
    )
    same = fact(ALICE, "Monaco Grand Prix", "round", 6, race_evidence(6), race_check("round", 6),
                scope={"season": 2026})
    check("已存别名视为同一条", same.record["id"] == legacy["id"], same.reason)
    check("不新增记录", len(store.list_memories(ALICE)) == 1)

    changed = fact(ALICE, "Monaco Grand Prix", "站次", 8, race_evidence(8, "2026-12-18T11:00:00"),
                   race_check("round", 8), scope={"season": 2026})
    check("已存别名参与冲突",
          changed.status == ACTIVE and changed.superseded == [legacy["id"]], changed.reason)
    check("两个值不同时注入", [r["value"] for r in store.list_injectable(ALICE)] == ["8"])

    store.add_memory(
        ALICE, "Silverstone Circuit", 9, kind=store.KIND_FACT, status=ACTIVE, source=USER,
        attribute="轮次", scope={"season": 2026},
        evidence={"tool": "lookup_race", "source": "Jolpica 赛历",
                  "called_at": "2026-12-18T10:00:00", "params": {"season": 2026},
                  "result": {"found": True, "season": 2026, "round": 9,
                             "race_name": "British Grand Prix"}},
    )
    migrated = guard.migrate_attribute_aliases(ALICE)
    check("迁移改写全部别名", migrated == 2, str(migrated))
    check("迁移后都是规范键",
          all(r["attribute"] == "round" for r in store.list_memories(ALICE, include_expired=True)))
    check("迁移幂等", guard.migrate_attribute_aliases(ALICE) == 0)


TESTS = (
    test_registry_integrity,
    test_path_matching,
    test_attribute_aliases,
    test_round_yes_points_no,
    test_field_binding,
    test_list_tools_and_params_scope,
    test_tools_without_scope,
    test_unregistered_tools,
    test_preference_unaffected,
    test_same_list_record,
    test_attribute_alias_unification,
    test_legacy_alias_records,
)


def run_isolated(fn) -> None:
    """每个用例用独立的空库，并打开长期记忆开关（默认关闭）。"""
    original = store.DB_PATH
    original_env = os.environ.get("F1_MEMORY_LONG_TERM")
    os.environ["F1_MEMORY_LONG_TERM"] = "on"
    with tempfile.TemporaryDirectory() as tmp:
        store.DB_PATH = Path(tmp) / "test_fact_fields.db"
        try:
            fn()
        finally:
            store.DB_PATH = original
            if original_env is None:
                os.environ.pop("F1_MEMORY_LONG_TERM", None)
            else:
                os.environ["F1_MEMORY_LONG_TERM"] = original_env


def main() -> int:
    for fn in TESTS:
        run_isolated(fn)
    print()
    if FAILURES:
        print(f"{len(FAILURES)} 项失败：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
