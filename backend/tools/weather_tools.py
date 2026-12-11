"""天气数据工具。"""

import logging

from .registry import registry
from ..data import openf1_client

logger = logging.getLogger(__name__)


async def _get_weather_forecast(year: int, round_num: int) -> dict:
    """获取比赛周末的天气数据。

    取练习赛期间的实际天气测量（OpenF1），作为正赛天气的参考。
    冲刺周末没有 FP2/FP3，只有 FP1 有数据。
    """
    weather_data = {}
    for session_type in ("FP1", "FP2", "FP3"):
        try:
            session_key = await openf1_client.get_session_key(year, round_num, session_type)
            if session_key is None:
                continue
            session_weather = await openf1_client.get_weather_data(session_key)
            if session_weather:
                weather_data[session_type] = session_weather
        except Exception as e:  # noqa: BLE001
            logger.warning(f"天气加载失败 {year} R{round_num} {session_type}: {e}")
            continue

    if not weather_data:
        return {"error": f"无法加载 {year} R{round_num} 的天气数据"}

    def _mean(key: str):
        vals = [s[key] for s in weather_data.values() if isinstance(s.get(key), (int, float))]
        return round(sum(vals) / len(vals), 1) if vals else None

    rainfall = any(s.get("rainfall") for s in weather_data.values())

    return {
        "source": f"基于 {', '.join(weather_data.keys())} 的实际天气数据（OpenF1）",
        "air_temp_c": _mean("air_temp"),
        "track_temp_c": _mean("track_temp"),
        "humidity_pct": _mean("humidity"),
        "rainfall_detected": rainfall,
        "wind_speed_kmh": _mean("wind_speed"),
        "forecast_note": (
            "练习赛期间测到降雨，建议关注降雨对策略的影响"
            if rainfall
            else "练习赛期间无降雨"
        ),
    }


registry.register(
    name="get_weather_forecast",
    description="获取F1比赛周末的天气数据：气温、赛道温度、湿度、降雨情况、风速。数据来源为练习赛期间的实际天气测量。",
    func=_get_weather_forecast,
    parameters_schema={
        "type": "object",
        "properties": {
            "year": {"type": "integer", "description": "赛季年份"},
            "round_num": {"type": "integer", "description": "比赛轮次"},
        },
        "required": ["year", "round_num"],
    },
    agents=["race_context"],
)
