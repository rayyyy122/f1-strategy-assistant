"""OpenF1 API 客户端 — 天气、练习赛长距离、正赛结果。

为什么不用 FastF1：fastf1 的 F1 账号登录强制要求 subscriptionToken
（fastf1/internals/f1account/login.py），没有有效 F1TV 订阅时所有 session 数据
都加载失败；且 token 没有 refresh 机制，过期必须重新登录。OpenF1 免费、无需凭证，
覆盖本项目需要的全部字段（weather / laps / stints / pit / session_result / drivers）。

单位约定：
- wind_speed：OpenF1 返回 m/s（2026 多场正赛实测均值 0.8–3.0、上限约 6.2），
  而下游（前端天气卡片、RL 特征）按 km/h 消费，这里统一 ×3.6。
- air_temperature / track_temperature：°C；humidity：%；rainfall：0/1。

round 映射：OpenF1 没有 round 字段，且存在取消/改期场次（2026：Bahrain、Saudi
取消，R16 改到马来西亚），不能按日期序号硬映射，必须用 Jolpica 的比赛日期 + 国家匹配。
"""

from __future__ import annotations

import logging
from datetime import date, datetime

import httpx

from ..harness.retry import retry_async

logger = logging.getLogger(__name__)

BASE_URL = "https://api.openf1.org/v1"
_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0)

# 比赛日期与 meeting date_start 的最大允许偏差（天）。
# 练习赛在周五、正赛在周日，Jolpica 给的是正赛日期，所以正常偏差是 2 天。
_MATCH_WINDOW_DAYS = 5

# 练习赛长距离：比该 stint 最快圈慢 3% 以上的圈视为非代表圈（进站圈 / 冷胎圈 / 交通阻塞）
_LONGRUN_TOLERANCE = 0.03
# 算退化率至少要几个点
_MIN_SLOPE_POINTS = 4
# 进站时长超过 5 分钟 = 比赛暂停（红旗），期间的换胎不计入进站次数
_SUSPENSION_PIT_SECONDS = 300

# 进程内缓存：一次请求里多个 Agent 会反复问同一场比赛，避免重复打 API
_MEETINGS_CACHE: dict[int, list[dict]] = {}
_SESSIONS_CACHE: dict[int, list[dict]] = {}
_DRIVERS_CACHE: dict[int, list[dict]] = {}
_MEETING_KEY_CACHE: dict[tuple[int, int], int | None] = {}

_SESSION_NAME_MAP = {
    "FP1": "Practice 1",
    "FP2": "Practice 2",
    "FP3": "Practice 3",
    "Q": "Qualifying",
    "R": "Race",
    "S": "Sprint",
    "SQ": "Sprint Qualifying",
}

# Jolpica 与 OpenF1 的国家名写法不一致的归一
_COUNTRY_ALIASES = {
    "uk": "united kingdom",
    "great britain": "united kingdom",
    "usa": "united states",
    "uae": "united arab emirates",
}


async def _get_json(path: str, params: dict | None = None):
    """带重试 + 超时的 GET。"""
    async def _attempt():
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.get(f"{BASE_URL}/{path}", params=params or {})
            resp.raise_for_status()
            return resp.json()

    return await retry_async(
        _attempt,
        name=f"openf1[{path}]",
        attempts=2,
        base_delay=0.5,
        max_delay=2.0,
    )


async def get_meetings(year: int) -> list[dict]:
    """某赛季全部 meetings（含季前测试，带缓存）。"""
    if year not in _MEETINGS_CACHE:
        rows = await _get_json("meetings", {"year": year})
        _MEETINGS_CACHE[year] = [r for r in rows if isinstance(r, dict)]
    return _MEETINGS_CACHE[year]


async def get_sessions(meeting_key: int) -> list[dict]:
    """某场比赛的全部 session（带缓存）。"""
    if meeting_key not in _SESSIONS_CACHE:
        rows = await _get_json("sessions", {"meeting_key": meeting_key})
        _SESSIONS_CACHE[meeting_key] = [r for r in rows if isinstance(r, dict)]
    return _SESSIONS_CACHE[meeting_key]


async def get_drivers(session_key: int) -> list[dict]:
    """某 session 的车手名单（driver_number / name_acronym / team_name，带缓存）。"""
    if session_key not in _DRIVERS_CACHE:
        rows = await _get_json("drivers", {"session_key": session_key})
        _DRIVERS_CACHE[session_key] = [r for r in rows if isinstance(r, dict)]
    return _DRIVERS_CACHE[session_key]


# ---- (year, round) → meeting_key ----

def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _norm_country(value: str | None) -> str:
    raw = (value or "").strip().lower().replace(".", "")
    return _COUNTRY_ALIASES.get(raw, raw)


async def resolve_meeting_key(year: int, round_num: int) -> int | None:
    """把 Jolpica 的 (year, round) 映射到 OpenF1 的 meeting_key。

    OpenF1 用 meeting_key，不提供 round；2026 赛季还存在取消场次与改期场次，
    按日期排序取序号会错位。这里用 Jolpica 该轮的比赛日期 + 国家做匹配：
    候选 = date_start 与正赛日期相差 ≤5 天且未取消的 meeting，
    国家一致优先，其次取日期最近的一个。
    """
    cache_key = (year, round_num)
    if cache_key in _MEETING_KEY_CACHE:
        return _MEETING_KEY_CACHE[cache_key]

    from . import jolpica_client

    try:
        schedule = await jolpica_client.get_season_schedule(year)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"openf1: 赛历加载失败 {year} R{round_num}: {e}")
        _MEETING_KEY_CACHE[cache_key] = None
        return None

    race = next((r for r in schedule if str(r.get("round")) == str(round_num)), None)
    if not race:
        logger.warning(f"openf1: Jolpica 赛历里没有 {year} R{round_num}")
        _MEETING_KEY_CACHE[cache_key] = None
        return None

    race_date = _parse_date(race.get("date"))
    country = _norm_country(race.get("Circuit", {}).get("Location", {}).get("country"))

    candidates: list[tuple[int, int, int, str]] = []
    for m in await get_meetings(year):
        name = m.get("meeting_name") or ""
        if "testing" in name.lower() or m.get("is_cancelled"):
            continue
        start = _parse_date(m.get("date_start"))
        if not race_date or not start:
            continue
        diff = abs((start - race_date).days)
        if diff > _MATCH_WINDOW_DAYS:
            continue
        country_match = bool(country) and _norm_country(m.get("country_name")) == country
        candidates.append((0 if country_match else 1, diff, int(m["meeting_key"]), name))

    if not candidates:
        logger.warning(f"openf1: {year} R{round_num} 在 ±{_MATCH_WINDOW_DAYS} 天内找不到对应 meeting")
        _MEETING_KEY_CACHE[cache_key] = None
        return None

    candidates.sort()
    country_rank, diff, meeting_key, name = candidates[0]
    if country_rank:
        logger.info(f"openf1: {year} R{round_num} 国家名不一致，按日期匹配到 {name}（差 {diff} 天）")
    else:
        logger.info(f"openf1: {year} R{round_num} → meeting_key={meeting_key} ({name}, 差 {diff} 天)")
    _MEETING_KEY_CACHE[cache_key] = meeting_key
    return meeting_key


async def get_session_key(year: int, round_num: int, session_name: str) -> int | None:
    """根据年份、轮次、节名称查找 OpenF1 的 session_key。

    Args:
        year: 赛季年份
        round_num: F1 轮次（Jolpica 口径）
        session_name: "FP1" | "FP2" | "FP3" | "Q" | "R" | "S" | "SQ"
                      或 OpenF1 原名（"Practice 1" / "Race" ...）

    Returns:
        session_key；冲刺周末没有 FP2/FP3 时返回 None。
    """
    meeting_key = await resolve_meeting_key(year, round_num)
    if meeting_key is None:
        return None

    target = _SESSION_NAME_MAP.get(session_name, session_name)
    for s in await get_sessions(meeting_key):
        if s.get("session_name") == target and not s.get("is_cancelled"):
            return s.get("session_key")

    logger.info(f"openf1: {year} R{round_num} 没有 {target}（冲刺周末或该节取消）")
    return None


# ---- 天气 ----

async def get_weather_forecast(
    year: int | None = None,
    session_key: int | None = None,
) -> list[dict]:
    """获取原始天气时序数据。

    Args:
        year: 赛季年份（可选，用于过滤）
        session_key: OpenF1 session key（可选）

    Returns:
        [{"air_temperature": 22.5, "track_temperature": 45.0,
          "humidity": 55.0, "rainfall": 0, "wind_speed": 3.2,
          "wind_direction": 180, "date": "..."}, ...]
    """
    params = {}
    if year:
        params["year"] = year
    if session_key:
        params["session_key"] = session_key

    rows = await _get_json("weather", params)
    return [r for r in rows if isinstance(r, dict)]


async def get_weather_data(session_key: int) -> dict:
    """某节比赛的天气均值（字段与原 fastf1_client.get_weather_data 对齐）。

    Returns:
        {"air_temp": °C, "track_temp": °C, "humidity": %, "rainfall": bool,
         "wind_speed": km/h}；无数据时返回 {}。
    """
    rows = await get_weather_forecast(session_key=session_key)
    if not rows:
        return {}

    def _avg(key: str) -> float | None:
        vals = [float(r[key]) for r in rows if isinstance(r.get(key), (int, float))]
        return sum(vals) / len(vals) if vals else None

    air, track = _avg("air_temperature"), _avg("track_temperature")
    humidity, wind_ms = _avg("humidity"), _avg("wind_speed")

    return {
        "air_temp": round(air, 1) if air is not None else None,
        "track_temp": round(track, 1) if track is not None else None,
        "humidity": round(humidity, 1) if humidity is not None else None,
        "rainfall": any(bool(r.get("rainfall")) for r in rows),
        # m/s → km/h
        "wind_speed": round(wind_ms * 3.6, 1) if wind_ms is not None else None,
    }


# ---- 练习赛长距离 ----

def _theil_sen_slope(xs: list[float], ys: list[float]) -> float | None:
    """Theil–Sen 斜率（所有点对斜率的中位数，秒/圈）。对单个异常圈不敏感。"""
    slopes = [
        (ys[j] - ys[i]) / (xs[j] - xs[i])
        for i in range(len(xs))
        for j in range(i + 1, len(xs))
        if xs[j] != xs[i]
    ]
    if not slopes:
        return None
    slopes.sort()
    mid = len(slopes) // 2
    return slopes[mid] if len(slopes) % 2 else (slopes[mid - 1] + slopes[mid]) / 2


def _split_runs(
    series: list[tuple[int, float]],
    min_laps: int,
    tolerance: float,
) -> list[list[tuple[int, float]]]:
    """把 stint 内的圈序列切成"连续代表圈"段。

    练习赛里同一个 stint 会混进大量非代表圈（回场圈、冷胎圈、交通阻塞圈），
    直接对整段做回归会把退化率拉爆（实测 Monza 出现过 3.7 秒/圈）。
    这里只保留不比该 stint 最快圈慢 tolerance 以上的圈，且圈号必须连续。
    """
    if not series:
        return []
    limit = min(d for _, d in series) * (1 + tolerance)

    runs: list[list[tuple[int, float]]] = []
    current: list[tuple[int, float]] = []
    prev: int | None = None
    for lap_no, dur in series:
        representative = dur <= limit
        if representative and (prev is None or lap_no == prev + 1):
            current.append((lap_no, dur))
        else:
            if len(current) >= min_laps:
                runs.append(current)
            current = [(lap_no, dur)] if representative else []
        prev = lap_no
    if len(current) >= min_laps:
        runs.append(current)
    return runs


async def get_practice_longruns(session_key: int, min_laps: int = 5) -> dict[str, list[dict]]:
    """从练习赛提取长距离数据（同一轮胎连续多圈）。

    数据源：stints（配方 + 起止圈）+ laps（圈速）。相比 FastF1 版本，
    这里额外给出 degradation_rate（秒/圈），补上 RL 特征一直缺的字段。

    Args:
        session_key: 练习赛 session_key
        min_laps: 最少连续代表圈数才算长距离

    Returns:
        {"VER": [{"compound": "MEDIUM", "laps": 8, "avg_time": 92.3,
                  "degradation_rate": 0.045}, ...], ...}
    """
    stints = await _get_json("stints", {"session_key": session_key})
    laps = await _get_json("laps", {"session_key": session_key})
    drivers = await get_drivers(session_key)

    acronym = {
        str(d.get("driver_number")): (d.get("name_acronym") or str(d.get("driver_number")))
        for d in drivers
    }

    # driver_number → {lap_number: lap_duration}（剔除出场圈与无圈速的圈）
    lap_map: dict[str, dict[int, float]] = {}
    for lap in laps:
        if not isinstance(lap, dict):
            continue
        dur = lap.get("lap_duration")
        num = lap.get("lap_number")
        if not isinstance(dur, (int, float)) or dur <= 0:
            continue
        if not isinstance(num, int) or lap.get("is_pit_out_lap"):
            continue
        lap_map.setdefault(str(lap.get("driver_number")), {})[num] = float(dur)

    result: dict[str, list[dict]] = {}
    for stint in stints:
        if not isinstance(stint, dict):
            continue
        driver_num = str(stint.get("driver_number"))
        code = acronym.get(driver_num)
        if not code:
            continue
        start, end = stint.get("lap_start"), stint.get("lap_end")
        if not isinstance(start, int) or not isinstance(end, int) or end < start:
            continue

        driver_laps = lap_map.get(driver_num, {})
        series = [(n, driver_laps[n]) for n in range(start, end + 1) if n in driver_laps]
        for run in _split_runs(series, min_laps, _LONGRUN_TOLERANCE):
            xs = [float(n) for n, _ in run]
            ys = [d for _, d in run]
            slope = _theil_sen_slope(xs, ys) if len(run) >= _MIN_SLOPE_POINTS else None
            result.setdefault(code, []).append({
                "compound": (stint.get("compound") or "UNKNOWN").upper(),
                "laps": len(run),
                "avg_time": round(sum(ys) / len(ys), 3),
                "degradation_rate": round(slope, 4) if slope is not None else 0.0,
            })

    return result


# ---- 正赛结果（赛后回填） ----

async def _extract_race_strategies(session_key: int, driver_info: dict[str, dict]) -> dict[str, dict]:
    """从正赛 stints + pit 推算每位车手的进站策略。

    判定依据是**实际换胎**，不是 stint 边界：
    - OpenF1 的 stint 边界包含"进站但没换胎"（tyre_age_at_start > 0），
      例如 Monaco 2026 红旗期间的大量进站；
    - 比赛暂停（维修区停留 >5 分钟）或全场 >= 一半车手同圈换胎 → 红旗换胎，不计入进站次数。

    Returns:
        {driver_code: {"stops": int, "strategy": "一停"/"二停"/...,
                       "compounds": [str], "pit_laps": [int]}, ...}
    """
    stints_raw = await _get_json("stints", {"session_key": session_key})
    pits_raw = await _get_json("pit", {"session_key": session_key})

    suspension_laps = {
        p["lap_number"]
        for p in pits_raw
        if isinstance(p, dict)
        and isinstance(p.get("lap_number"), int)
        and isinstance(p.get("pit_duration"), (int, float))
        and p["pit_duration"] > _SUSPENSION_PIT_SECONDS
    }

    by_driver: dict[str, list[dict]] = {}
    for s in stints_raw:
        if not isinstance(s, dict):
            continue
        start, end = s.get("lap_start"), s.get("lap_end")
        if not isinstance(start, int) or not isinstance(end, int) or end < start:
            continue  # 跳过空 stint（如 lap_start=1, lap_end=0）
        by_driver.setdefault(str(s.get("driver_number")), []).append(s)
    for seq in by_driver.values():
        seq.sort(key=lambda x: x.get("stint_number") or 0)

    # 合并"进站未换胎"的 stint，得到真正的轮胎段
    tyre_stints: dict[str, list[dict]] = {}
    for num, seq in by_driver.items():
        merged: list[dict] = []
        for s in seq:
            age = s.get("tyre_age_at_start")
            if merged and isinstance(age, (int, float)) and age > 0:
                merged[-1] = {**merged[-1], "lap_end": s.get("lap_end")}
            else:
                merged.append(dict(s))
        tyre_stints[num] = merged

    change_counts: dict[int, int] = {}
    for merged in tyre_stints.values():
        for s in merged[1:]:
            lap = s.get("lap_start")
            if isinstance(lap, int):
                change_counts[lap] = change_counts.get(lap, 0) + 1

    threshold = max(len(tyre_stints) // 2, 1)
    red_flag_laps: set[int] = set()
    for lap in suspension_laps:
        red_flag_laps.update({lap - 1, lap, lap + 1})
    for lap, count in change_counts.items():
        if count >= threshold:
            red_flag_laps.update({lap - 1, lap, lap + 1})

    strategies: dict[str, dict] = {}
    for num, merged in tyre_stints.items():
        if not merged:
            continue
        code = (driver_info.get(num) or {}).get("name_acronym") or num
        pit_laps = [
            s["lap_start"]
            for s in merged[1:]
            if isinstance(s.get("lap_start"), int) and s["lap_start"] not in red_flag_laps
        ]
        if not pit_laps:
            continue  # 零停不进策略表（与原 FastF1 实现一致）

        stops = len(pit_laps)
        strategies[code] = {
            "stops": stops,
            "strategy": "一停" if stops == 1 else "二停" if stops == 2 else f"{stops}停",
            "compounds": [(s.get("compound") or "UNKNOWN").upper() for s in merged],
            "pit_laps": pit_laps,
        }
    return strategies


async def get_race_result(year: int, round_num: int) -> dict:
    """加载真实比赛结果（正赛排名）+ 每车手进站策略。

    数据源：OpenF1 session_result（官方分类，含 DNF/DNS/DSQ）+ stints/pit（进站策略）
    + 排位赛 session_result（发车格）。不再受 FastF1 的 500 calls/h 限流影响。

    Returns:
        {"year", "round", "source": "openf1",
         "results": [{"driver", "driver_code", "team", "position", "status",
                      "classified", "points", "grid", "laps_completed", "gap_to_leader"}, ...],
         "strategies": {...}}；失败时返回 {"error": ...}
    """
    race_key = await get_session_key(year, round_num, "R")
    if race_key is None:
        return {"error": f"OpenF1 找不到 {year} R{round_num} 的正赛 session"}

    rows = await _get_json("session_result", {"session_key": race_key})
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return {"error": f"OpenF1 暂无 {year} R{round_num} 的正赛结果（比赛可能尚未结束）"}

    driver_info = {str(d.get("driver_number")): d for d in await get_drivers(race_key)}

    # 发车格：排位赛 session_result 的名次
    grid_map: dict[str, int] = {}
    qual_key = await get_session_key(year, round_num, "Q")
    if qual_key is not None:
        try:
            for q in await _get_json("session_result", {"session_key": qual_key}):
                if isinstance(q, dict) and isinstance(q.get("position"), int):
                    grid_map[str(q.get("driver_number"))] = q["position"]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"openf1: {year} R{round_num} 排位赛结果加载失败，发车格留空: {e}")

    try:
        strategies = await _extract_race_strategies(race_key, driver_info)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"openf1: {year} R{round_num} 进站策略提取失败: {e}")
        strategies = {}

    results = []
    for row in rows:
        num = str(row.get("driver_number"))
        d = driver_info.get(num, {})
        dnf, dns, dsq = bool(row.get("dnf")), bool(row.get("dns")), bool(row.get("dsq"))
        status = "DSQ" if dsq else "DNS" if dns else "DNF" if dnf else "Finished"
        pos = row.get("position")
        first, last = d.get("first_name"), d.get("last_name")
        full_name = f"{first} {last}".strip() if first and last else (d.get("full_name") or num)

        results.append({
            "driver": full_name,
            "driver_code": d.get("name_acronym") or num,
            "team": d.get("team_name", ""),
            "position": pos if isinstance(pos, int) else 99,
            "status": status,
            "classified": str(pos) if isinstance(pos, int) else status,
            "points": float(row.get("points") or 0),
            "grid": grid_map.get(num),
            "laps_completed": row.get("number_of_laps"),
            "gap_to_leader": row.get("gap_to_leader"),
        })

    results.sort(key=lambda x: x["position"])
    return {
        "year": year,
        "round": round_num,
        "source": "openf1",
        "results": results,
        "strategies": strategies,
    }
