"""Agent 编排器——根据 Intent 调度 Agent 团队，流式推送 SSE 事件。"""

import asyncio
import json
import re
import time
from typing import AsyncGenerator

from .router import route_intent
from .logger import get_logger
from . import guardrails
from ..agents.race_context import create_agent as create_race_context
from ..agents.tire_strategist import create_agent as create_tire_strategist
from ..agents.competitor_analyst import create_agent as create_competitor_analyst
from ..agents.synthesis import create_agent as create_synthesis
from ..agents.intake import create_agent as create_intake
from ..memory.manager import MemoryManager
from ..memory.trace_store import save_trace
from ..memory.evidence import collect_evidence
from ..models.schemas import Intent

logger = get_logger(__name__)

# Agent 工厂
AGENT_FACTORIES = {
    "race_context": create_race_context,
    "tire_strategist": create_tire_strategist,
    "competitor_analyst": create_competitor_analyst,
    "synthesis": create_synthesis,
    "intake": create_intake,
}

_OFF_TOPIC_REPLY = """这个问题我帮不上忙 🏁 我是 **F1 策略助手**，只聊 F1 和赛车。

可以试试这些：

- **赛前策略分析** — "分析 2026 美国大奖赛的轮胎策略"
- **赛后复盘** — "总结下刚刚的新加坡大奖赛"
- **赛道信息** — "介绍摩纳哥赛道"
- **F1 知识** — "什么是 DRS"、"2026 赛季现在积分榜怎样"
"""

_GREETING_REPLY = """你好！我是 **F1 策略助手** 🏁 可以帮你做这些：

- **赛前策略分析** — "分析 2026 美国大奖赛的轮胎策略"
- **赛后复盘** — "总结下刚刚的新加坡大奖赛"
- **赛道信息** — "介绍摩纳哥赛道"
- **F1 知识问答** — "什么是 DRS"、"2026 赛季现在积分榜怎样"

想聊哪一场，直接说赛道名或年份就行。
"""

_THANKS_REPLY = "不客气 🏁 想继续分析哪一场，或者有别的 F1 问题，随时说。"

_FAREWELL_REPLY = "下次见 🏁 想聊 F1 随时回来。"

# greeting mode 的 kind → 固定话术 / 路由提示文案
_GREETING_REPLIES = {
    "hello": _GREETING_REPLY,
    "capability": _GREETING_REPLY,
    "thanks": _THANKS_REPLY,
    "farewell": _FAREWELL_REPLY,
}

_GREETING_LABELS = {
    "hello": "识别为：问候",
    "capability": "识别为：功能咨询",
    "thanks": "识别为：致谢",
    "farewell": "识别为：告别",
}


# 需要沿用上一轮比赛上下文的模式（追问 / 赛后复盘）
_CONTINUATION_MODES = ("post_race", "follow_up")


def _prompt_names_race(prompt: str) -> bool:
    """prompt 是否点名了具体比赛（赛道名或显式轮次）。"""
    from ..tools.circuit_tools import _resolve_track_key

    if _resolve_track_key(prompt):
        return True
    return bool(re.search(r"第\s*\d+\s*站|round\s*\d+|\b[rR]\s*\d+\b", prompt))


def _inherit_race_context(intent: Intent, prompt: str, prev_race: dict | None) -> Intent:
    """追问/复盘沿用上一轮已确认的比赛；用户明确指定的新比赛优先。

    router 在本轮没给轮次时（例如 2026 赛季静态赛道映射失效、或 LLM 没填），
    用上一轮已确认的 season+round 兜底，避免"那实际结果呢"退化成澄清或落到别的场次。
    """
    if not prev_race or intent.mode not in _CONTINUATION_MODES:
        return intent

    explicit_year = bool(re.search(r"20\d{2}", prompt))
    if not explicit_year and intent.season != prev_race["season"]:
        logger.info(
            f"上下文继承：{intent.mode} season={intent.season} → 上一轮已确认的 {prev_race['season']}"
        )
        intent.season = prev_race["season"]

    if intent.season == prev_race["season"] and not _prompt_names_race(prompt):
        if intent.round != prev_race["round"]:
            logger.info(
                f"上下文继承：{intent.mode} round={intent.round} → 上一轮已确认的 R{prev_race['round']}"
            )
        intent.round = prev_race["round"]
        intent.race_name = intent.race_name or prev_race.get("race_name")
    return intent


def _clear_analysis_if_switched(memory: MemoryManager, season, round_num) -> bool:
    """本轮场次与上一轮已确认的不同（切站）时，清掉上一站的分析结果。"""
    prev = memory.get_confirmed_race()
    if not prev or (prev["season"], prev["round"]) == (int(season), int(round_num)):
        return False
    logger.info(
        f"切站：{prev['season']} R{prev['round']} → {season} R{round_num}，清除上一站分析结果"
    )
    memory.clear_analysis()
    return True


def _reset_analysis_for_new_race(memory: MemoryManager, season, round_num) -> None:
    """新一轮完整分析开始前清掉旧分析结果，避免追问时新旧两站混用。"""
    _clear_analysis_if_switched(memory, season, round_num)
    memory.start_new_analysis()


async def _recover_race_from_history(history: list[dict]) -> dict | None:
    """工作记忆为空（如服务重启后）时，从对话历史恢复上一轮已确认的比赛。

    只恢复比赛上下文，不恢复分析结果：重启后没有结构化输出可用，
    追问时必须如实说明，而不是编造上一轮的分析。
    """
    from .router import _extract_season_round_from_history

    season, round_num = _extract_season_round_from_history(history)
    if season is None:
        return None

    # 优先用最近一条点名赛道的用户消息做赛历权威解析（2026 起静态赛道映射不可用）
    for msg in reversed(history):
        if msg.get("role") != "user":
            continue
        text = str(msg.get("content", ""))
        if not _prompt_names_race(text):
            continue
        resolved = await _resolve_race_from_prompt(season, text)
        if resolved:
            return {
                "season": int(season),
                "round": int(resolved["round"]),
                "race_name": resolved.get("race_name"),
            }
        break

    if round_num is not None:
        return {"season": int(season), "round": int(round_num), "race_name": None}
    return None


async def handle_prompt(
    prompt: str,
    history: list[dict] | None = None,
    memory: MemoryManager | None = None,
    owner_id: str | None = None,
    session_id: str | None = None,
) -> AsyncGenerator[dict, None]:
    """处理用户 prompt，流式返回 SSE 事件。

    流程：
    1. Router 分类
    2. 根据 mode 加载数据
    3. 调度 Agent 执行
    4. 存入记忆 + 轨迹
    """
    if memory is None:
        memory = MemoryManager()

    history = history or []

    # ---- 聊天里的明确纠正（M1-4f）----
    # 开关关闭或归属不明时既不识别也不创建记忆；识别到纠正就直接处理，不再走常规路由。
    if owner_id:
        from ..config import long_term_memory_enabled
        from ..memory import correction_intake

        if long_term_memory_enabled():
            # 上一轮问过「以后都这样，还是只是这一次」时，这句回答先按待确认内容处理（M1-4l）
            pending = correction_intake.peek_pending(owner_id, session_id)
            if pending is not None:
                verdict = correction_intake.classify_reply(prompt)
                if verdict is not None:
                    # 先清候选再处理：同一句「以后都这样」不会被确认两次
                    correction_intake.clear_pending(owner_id, session_id)
                    pending_correction, original_prompt = pending
                    if verdict == correction_intake.CANCEL:
                        async for event in _memory_events("好的，不记。"):
                            yield event
                        return
                    from dataclasses import replace

                    if verdict == correction_intake.AMBIGUOUS:
                        confirmed = replace(pending_correction, intent=correction_intake.UNKNOWN)
                        said = original_prompt
                    else:
                        confirmed = replace(pending_correction, intent=verdict)
                        said = f"{original_prompt}（用户确认：{prompt}）"
                    async for event in _handle_correction(confirmed, said, owner_id, session_id):
                        yield event
                    return
                # 不是对澄清问题的回答：按切换话题处理，旧候选作废，
                # 之后单独回复「以后都这样」不能再确认它（M1-4n）
                correction_intake.clear_pending(owner_id, session_id)
            correction = await correction_intake.detect(prompt)
            if correction is not None:
                correction_intake.clear_pending(owner_id, session_id)  # 新的纠正覆盖旧候选
                async for event in _handle_correction(correction, prompt, owner_id, session_id):
                    yield event
                return
    event_queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    total_start = time.time()

    # 快照 token tracker 起始值（用于本次请求的增量统计）
    from .logger import token_tracker
    start_input = token_tracker.total_input
    start_output = token_tracker.total_output

    # ---- Step 0: 路由 ----
    # 先取上一轮已确认的比赛，再路由。本轮意图要等场次确认后才写回工作记忆，
    # 否则"那实际结果呢"这类追问会先把上一轮的 season/round 擦掉。
    prev_race = memory.get_confirmed_race()

    # 重启恢复：进程内工作记忆为空时，从请求历史里找回上一轮已确认的比赛
    if prev_race is None and history:
        prev_race = await _recover_race_from_history(history)
        if prev_race:
            logger.info(
                f"重启恢复：从历史恢复已确认比赛 {prev_race['season']} R{prev_race['round']}"
                "（只恢复场次，不恢复分析结果）"
            )
            memory.set_confirmed_race(
                prev_race["season"], prev_race["round"], prev_race.get("race_name")
            )

    # 有分析上下文 = 工作记忆里还留着分析结果，或已确认场次（含从历史恢复的）。
    # 路由器据此把「为什么选硬胎」这类追问稳定判成 follow_up，不受中间夹了普通问答影响。
    intent = await route_intent(
        prompt,
        history,
        has_analysis_context=prev_race is not None or memory.has_analysis(),
    )
    intent = _inherit_race_context(intent, prompt, prev_race)
    logger.info(f"Router → mode={intent.mode}, season={intent.season}, round={intent.round}")

    # 路由识别结果只写后台日志，不再作为 SSE 事件下发给前端（用户不需要看到内部模式名）
    routing_msg = _routing_message(intent)
    logger.info(
        f"Router → {routing_msg} (mode={intent.mode}, season={intent.season}, round={intent.round})"
    )

    # ---- 长期记忆检索入口（M1-3）----
    # 各流程在最终确认赛季/轮次之后再取注入块；开关关闭或归属不明时不会碰存储。
    memory_lookup = _make_memory_lookup(owner_id, prompt, history)

    # 快问、赛道介绍与降级追问也要拿到已确认的场次（M1-3f）：
    # router 优先，没有再用会话里已确认的比赛；轮次只在赛季一致时才回退，避免跨赛季混用。
    confirmed = memory.get_confirmed_race() or {}
    ctx_season = intent.season if intent.season is not None else confirmed.get("season")
    ctx_round = intent.round
    if ctx_round is None and confirmed.get("season") == ctx_season:
        ctx_round = confirmed.get("round")

    # ---- 根据 mode 分发 ----
    # 使用 drain helper 在 Agent 执行时同步抽取 event_queue 的流式事件
    try:
        if intent.mode == "pre_race":
            # pre_race 之前先过 intake gate：缺字段就反问、不进策略分析
            async for event in _drain_with(
                _run_intake_then_pre_race(intent, prompt, history, event_queue, memory,
                                            memory_lookup=memory_lookup, owner_id=owner_id),
                event_queue,
            ):
                yield event

        elif intent.mode == "post_race":
            async for event in _drain_with(
                _run_post_race(intent, prompt, event_queue, memory,
                                memory_lookup=memory_lookup, owner_id=owner_id),
                event_queue,
            ):
                yield event

        elif intent.mode == "follow_up":
            # 追问保留上一轮已确认的比赛与分析结果
            memory.start_follow_up()
            # follow_up 只复用工作记忆里的上游输出，而工作记忆是进程内状态：
            # 后端重启后、或新进程里打开的旧会话，分析结果是空的。此时按可用历史回答，
            # 并明确告知结构化结果已不在 —— 不虚构上一轮的分析。
            if memory.has_analysis():
                async for event in _drain_with(
                    _run_follow_up(intent, prompt, event_queue, memory,
                                    memory_lookup=memory_lookup, history=history,
                                    season=ctx_season, round_num=ctx_round),
                    event_queue,
                ):
                    yield event
            else:
                logger.info("follow_up 无结构化分析结果（重启或会话切换），按历史回答并说明限制")
                async for event in _drain_with(
                    _run_quick(prompt, event_queue, memory, force_tool=False, history=history,
                               degraded_context=True, memory_lookup=memory_lookup, mode=intent.mode,
                               season=ctx_season, round_num=ctx_round),
                    event_queue,
                ):
                    yield event

        elif intent.mode == "track_info":
            async for event in _drain_with(
                _run_quick(prompt, event_queue, memory, force_tool=True, history=history,
                           memory_lookup=memory_lookup, mode=intent.mode,
                           season=ctx_season, round_num=ctx_round),
                event_queue,
            ):
                yield event

        elif intent.mode == "greeting":
            # 纯问候/寒暄：确定性短路，固定话术，不启动任何 Agent（零额外 LLM 成本）
            kind = intent.params.get("kind", "hello")
            yield {"type": "agent_start", "agent": "scope_guard"}
            yield {"type": "agent_text", "agent": "scope_guard", "delta": _GREETING_REPLIES.get(kind, _GREETING_REPLY)}
            yield {"type": "agent_complete", "agent": "scope_guard"}

        elif intent.mode == "off_topic":
            # 与 F1 无关：直接短路，固定话术，不启动任何 Agent（零额外 LLM 成本）

            yield {"type": "agent_start", "agent": "scope_guard"}
            yield {"type": "agent_text", "agent": "scope_guard", "delta": _OFF_TOPIC_REPLY}
            yield {"type": "agent_complete", "agent": "scope_guard"}

        else:
            # quick_question 或未知 mode：不强制工具
            async for event in _drain_with(
                _run_quick(prompt, event_queue, memory, force_tool=False, history=history,
                           memory_lookup=memory_lookup, mode=intent.mode,
                           season=ctx_season, round_num=ctx_round),
                event_queue,
            ):
                yield event
    except Exception as e:
        logger.error(f"Agent 执行失败: {e}", exc_info=True)
        yield {"type": "error", "message": f"分析失败: {e}"}

    # ---- 最终事件 ----
    elapsed = round(time.time() - total_start, 1)
    usage = {
        "input_tokens": token_tracker.total_input - start_input,
        "output_tokens": token_tracker.total_output - start_output,
    }
    logger.info(f"完成，耗时 {elapsed}s, tokens={usage}")

    yield {"type": "complete", "elapsed_s": elapsed, "usage": usage}


async def _compute_next_missing(extracted: dict) -> dict | None:
    """按 season→race→team→driver 顺序找第一个缺失字段，调工具生成 options。

    返回 None 表示 4 字段齐全。
    """
    season = extracted.get("season")
    round_num = extracted.get("round")
    team = extracted.get("team")
    driver = extracted.get("driver")

    # ---- Step 1: season ----
    if not season:
        from .time_context import current_season
        cs = current_season()
        years = list(range(cs, cs - 9, -1))  # 当前赛季回退 8 年
        options = [
            {"value": str(y), "label": f"{y} 赛季{'（当前）' if y == cs else ''}"}
            for y in years
        ]
        options.append({"value": "other", "label": "更早赛季（请直接输入年份）"})
        return {
            "field": "season",
            "label": "赛季",
            "prompt_hint": "你想分析哪个赛季的比赛？",
            "options": options,
        }

    try:
        season_int = int(season)
    except (ValueError, TypeError):
        return {
            "field": "season",
            "label": "赛季",
            "prompt_hint": f"无法识别赛季 '{season}'，请重新选择",
            "options": [],
        }

    # ---- Step 2: race（round + race_name）----
    if not round_num:
        from ..tools.team_driver_tools import _lookup_race
        sched_result = await _lookup_race(season_int, "")
        schedule = sched_result.get("schedule", [])
        options = [
            {
                "value": str(r["round"]),
                "label": _race_label_cn(r),
            }
            for r in schedule
        ]
        return {
            "field": "race",
            "label": "比赛",
            "prompt_hint": f"{season_int} 赛季你想分析哪一站？",
            "options": options,
        }

    # ---- Step 3: team ----
    if not team:
        from ..tools.team_driver_tools import _list_season_teams
        result = await _list_season_teams(season_int)
        teams = result.get("teams", [])
        options = [
            {"value": t["value"], "label": _team_label_cn(t["value"])}
            for t in teams
        ]
        return {
            "field": "team",
            "label": "车队",
            "prompt_hint": "针对哪个车队的策略？",
            "options": options,
        }

    # ---- Step 4: driver ----
    if not driver:
        from ..tools.team_driver_tools import _lookup_team
        result = await _lookup_team(team, season_int)
        drivers = result.get("drivers", []) if result.get("found") else []
        options = [
            {"value": d, "label": _driver_label_cn(d)}
            for d in drivers
        ]
        return {
            "field": "driver",
            "label": "车手",
            "prompt_hint": f"{team} 的哪位车手？",
            "options": options,
        }

    return None  # 4 字段齐全


# ---- 中文显示映射（label 用，value 仍是规范英文名）----

_TEAM_CN: dict[str, str] = {
    "Red Bull Racing": "红牛", "Ferrari": "法拉利", "Mercedes": "梅赛德斯",
    "McLaren": "迈凯伦", "Aston Martin": "阿斯顿马丁", "Alpine": "阿尔派",
    "Williams": "威廉姆斯", "Racing Bulls": "小红牛", "RB": "小红牛",
    "Kick Sauber": "索伯", "Sauber": "索伯", "Audi": "奥迪",
    "Haas": "哈斯", "Cadillac": "凯迪拉克",
    # 历史车队
    "Renault": "雷诺", "Force India": "印度力量", "Lotus": "莲花",
    "Toro Rosso": "红牛二队", "AlphaTauri": "阿尔法塔利", "Alfa Romeo": "阿尔法罗密欧",
    "Caterham": "卡特汉姆", "Manor": "马诺", "HRT": "HRT",
    "Marussia": "玛鲁西亚",
}

_DRIVER_CN: dict[str, str] = {
    "Max Verstappen": "维斯塔潘", "Sergio Perez": "佩雷兹",
    "Charles Leclerc": "勒克莱尔", "Carlos Sainz": "塞恩斯",
    "Lewis Hamilton": "汉密尔顿", "George Russell": "拉塞尔",
    "Lando Norris": "诺里斯", "Oscar Piastri": "皮亚斯特里",
    "Fernando Alonso": "阿隆索", "Lance Stroll": "斯特罗尔",
    "Pierre Gasly": "加斯利", "Esteban Ocon": "奥康",
    "Alexander Albon": "阿尔本", "Logan Sargeant": "萨金特",
    "Daniel Ricciardo": "里卡多", "Yuki Tsunoda": "角田裕毅",
    "Valtteri Bottas": "博塔斯", "Zhou Guanyu": "周冠宇",
    "Kevin Magnussen": "马格努森", "Nico Hulkenberg": "霍肯伯格",
    "Andrea Kimi Antonelli": "安东内利", "Franco Colapinto": "科拉平托",
    "Liam Lawson": "劳森", "Isack Hadjar": "哈贾尔",
    "Gabriel Bortoleto": "博尔托莱托", "Oliver Bearman": "贝尔曼",
    "Arvid Lindblad": "林德布拉德",
}

_RACE_CN: dict[str, str] = {
    "Bahrain": "巴林", "Saudi Arabian": "沙特", "Australian": "澳大利亚",
    "Japanese": "日本", "Chinese": "中国", "Miami": "迈阿密",
    "Emilia Romagna": "伊莫拉", "Monaco": "摩纳哥", "Canadian": "加拿大",
    "Spanish": "西班牙", "Austrian": "奥地利", "British": "英国",
    "Hungarian": "匈牙利", "Belgian": "比利时", "Dutch": "荷兰",
    "Italian": "意大利", "Azerbaijan": "阿塞拜疆", "Singapore": "新加坡",
    "United States": "美国", "Mexico City": "墨西哥城", "Brazilian": "巴西",
    "Las Vegas": "拉斯维加斯", "Qatar": "卡塔尔", "Abu Dhabi": "阿布扎比",
    "Barcelona": "巴塞罗那",
}


def _race_label_cn(race: dict) -> str:
    """生成赛事中文标签：'摩纳哥大奖赛 (Monaco GP, 第8站, 2026-06-07)'"""
    name = race.get("race_name", "")
    short = name.replace(" Grand Prix", "").strip()
    cn = _RACE_CN.get(short, short)
    rnd = race.get("round", "?")
    date = race.get("date", "")
    en_short = f"{short} GP" if short else name
    suffix = f"第{rnd}站"
    if date:
        suffix += f", {date}"
    return f"{cn}大奖赛 ({en_short}, {suffix})" if cn != short else f"{en_short} (第{rnd}站, {date})"


def _team_label_cn(team_en: str) -> str:
    """生成车队中文标签：'法拉利 (Ferrari)'"""
    cn = _TEAM_CN.get(team_en)
    return f"{cn} ({team_en})" if cn else team_en


def _alias_in_prompt(alias: str, prompt_l: str) -> bool:
    """别名是否出现在（已转小写的）prompt 里。

    英文别名要求词边界，避免 "rb" 命中 "Nürburgring" 这类误匹配；中文别名直接子串。
    """
    if re.fullmatch(r"[a-z0-9][a-z0-9 .\-]*", alias):
        return re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", prompt_l) is not None
    return alias in prompt_l


def _driver_label_cn(driver_en: str) -> str:
    """生成车手中文标签：'勒克莱尔 (Charles Leclerc)'"""
    cn = _DRIVER_CN.get(driver_en)
    return f"{cn} ({driver_en})" if cn else driver_en


async def _extract_fields_from_prompt(extracted: dict, prompt: str) -> dict:
    """代码级兜底提取：intake LLM 偶发漏提用户已给的字段（尤其反问回填的规范英文名），
    用真实名单在 prompt 里做子串匹配补回。只补缺失字段，不覆盖 LLM 已确认的值。
    """
    from ..tools.team_driver_tools import _TEAM_ALIASES, _list_season_teams, _lookup_team

    try:
        season = int(extracted.get("season"))
    except (TypeError, ValueError):
        return extracted  # 没有 season 查不了名单，保持原样

    prompt_l = prompt.lower()

    # round：赛道名 / "第N站" → 当年赛历权威匹配
    if not extracted.get("round"):
        resolved = await _resolve_race_from_prompt(season, prompt)
        if resolved:
            extracted["round"] = resolved["round"]
            extracted.setdefault("race_name", resolved.get("race_name"))

    # team：该赛季真实车队名单（英文名 + 中文别名）子串匹配
    if not extracted.get("team"):
        try:
            teams = (await _list_season_teams(season)).get("teams", [])
        except Exception:  # noqa: BLE001
            teams = []
        team_values = {t.get("value", "") for t in teams if t.get("value")}
        # 按"命中的写法"长度排序，长名优先：
        # 避免 "Racing Bulls" 抢在 "Red Bull Racing" 前面，也避免 "小红牛" 里的 "红牛"
        # 先命中 Red Bull Racing
        hits = [
            (len(token), value)
            for value in team_values
            for token in (value.lower(), _TEAM_CN.get(value))
            if token and token in prompt_l
        ]
        if hits:
            _, value = max(hits)
            extracted["team"] = value
            logger.info(f"Intake 兜底提取 team={value}（prompt 子串匹配）")
        if not extracted.get("team"):
            # 别名表兜底：prompt 里写的是 "RB F1 Team"（Jolpica 口径）/ "小红牛" 这类非规范名，
            # 规范名和中文标签都匹配不上时，扫别名表再核验该规范名确实存在于该赛季
            for alias in sorted(_TEAM_ALIASES, key=len, reverse=True):
                if not _alias_in_prompt(alias, prompt_l):
                    continue
                canonical = _TEAM_ALIASES[alias]
                if canonical in team_values:
                    extracted["team"] = canonical
                    logger.info(f"Intake 兜底提取 team={canonical}（prompt 别名 {alias!r}）")
                    break

    # driver：该车队车手名单，全名 / 姓氏 / 中文名匹配
    if not extracted.get("driver") and extracted.get("team"):
        try:
            res = await _lookup_team(extracted["team"], season)
            drivers = res.get("drivers", []) if res.get("found") else []
        except Exception:  # noqa: BLE001
            drivers = []
        for name in sorted(drivers, key=len, reverse=True):
            parts = name.split()
            last = parts[-1] if parts else ""
            cn = _DRIVER_CN.get(name)
            if (
                name.lower() in prompt_l
                or (len(last) >= 4 and last.lower() in prompt_l)
                or (cn and cn in prompt)
            ):
                extracted["driver"] = name
                logger.info(f"Intake 兜底提取 driver={name}（prompt 子串匹配）")
                break

    return extracted


async def _handle_correction(correction, prompt: str, owner_id: str, session_id: str | None):
    """处理聊天里的一条明确纠正：写入、说明临时指令不落库，或先澄清。"""
    from ..memory import fact_verifier
    from ..memory import long_term_store as memory_store
    from ..memory import write_guard as memory_guard
    from ..memory import correction_intake
    from ..memory.correction_intake import TEMPORARY, UNKNOWN

    if correction.intent == TEMPORARY:
        reply = "这次的说法我只按本次对话处理，不会写进长期记忆。"
    elif correction.intent == UNKNOWN:
        # 先把待确认内容按（用户，会话）暂存，等用户下一句回答（M1-4l）
        correction_intake.remember_pending(owner_id, session_id, correction, prompt)
        reply = (
            f"你是说以后「{correction.entity}」都这样理解，还是只是这一次？"
            "确认后我再记下来。"
        )
    else:
        evidence = evidence_check = None
        entity, attribute, value, scope = (
            correction.entity, correction.attribute, correction.value, correction.scope,
        )
        if correction.kind == "fact":
            verified, reason = await fact_verifier.verify(entity, attribute, value, scope)
            if verified is None:
                reply = f"这条比赛事实没能核实（{reason}），我没有写入。"
                async for event in _memory_events(reply):
                    yield event
                return
            entity, attribute, value, scope = (
                verified.entity, verified.attribute, verified.value, verified.scope,
            )
            evidence, evidence_check = verified.evidence, verified.evidence_check

        decision = memory_guard.submit_correction(
            owner_id, entity, attribute, value, prompt,
            source=memory_store.SOURCE_USER_EXPLICIT,
            kind=memory_store.KIND_FACT if correction.kind == "fact" else memory_store.KIND_PREFERENCE,
            scope=scope,
            update_intent=memory_guard.UPDATE_INTENT_PERMANENT,
            evidence=evidence,
            evidence_check=evidence_check,
            source_session_id=session_id,
        )
        if decision.rejected:
            reply = f"没能记住这条纠正：{decision.reason}"
        elif decision.status == memory_store.STATUS_PENDING:
            reply = f"已记下，但与已有记忆冲突，暂时不会生效（{decision.reason}）。"
        else:
            record = decision.record or {}
            attribute_text = f"的{record.get('attribute')}" if record.get("attribute") else ""
            reply = (
                f"已记住：「{record.get('entity')}」{attribute_text} = {record.get('value')}，"
                "新会话里也会这样理解。"
            )

    async for event in _memory_events(reply):
        yield event


async def _memory_events(reply: str):
    """记忆相关的固定回复：只走 scope_guard，不进常规路由与 Agent。"""
    yield {"type": "agent_start", "agent": "scope_guard", "label": "记忆"}
    yield {"type": "agent_text", "agent": "scope_guard", "delta": reply}
    yield {"type": "agent_complete", "agent": "scope_guard"}


def _intent_text(intent) -> str:
    """路由识别出的车队/车手/赛事名，拼进实体匹配文本。"""
    return " ".join(
        str(x) for x in (getattr(intent, "team", None), getattr(intent, "driver", None),
                         getattr(intent, "race_name", None))
        if x
    )


def _make_memory_lookup(owner_id, prompt, history):
    """生成「按当前上下文取长期记忆注入块」的协程。

    各流程在最终确认赛季/轮次之后调用它；检索或临时指代判断失败都只记警告。
    """
    from ..memory import override_filter
    from ..memory import retrieval

    # 同一请求内、相同输入的判定结果复用，避免 intake 与正式分析重复调用模型（M1-3i）
    decided: dict[tuple, set[str]] = {}

    async def lookup(*, mode, extra_text: str = "", season=None, round_num=None) -> str:
        text = " ".join(str(x) for x in (prompt, extra_text) if x)
        result = retrieval.retrieve(
            owner_id, text, mode=mode, history=history, season=season, round_num=round_num,
        )
        records = result.records
        if records:
            # 当前明确指令优先（M1-3c）：本次说了不同的临时说法，就不注入冲突的长期偏好
            key = (prompt, tuple(r.get("id") for r in records))
            if key not in decided:
                decided[key] = await override_filter.decide_excluded(prompt, records)
            records = [r for r in records if r.get("id") not in decided[key]]
        if records or result.notes:
            logger.info(f"长期记忆注入 {len(records)} 条、提示 {len(result.notes)} 条（owner={owner_id}）")
        return retrieval.render_memory_block(
            retrieval.RetrievalResult(records=records, notes=result.notes)
        )

    return lookup


async def _memory_block(lookup, **kwargs) -> str:
    """取注入块；没有 lookup 或出错时返回空串，让原有分析继续。"""
    if lookup is None:
        return ""
    try:
        return await lookup(**kwargs)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"长期记忆检索失败，继续原有分析: {e}")
        return ""


def _turn_directives(prompt: str) -> str:
    """本轮明确指定的临时指代（M1-5b），作为独立字段传给 Agent。

    纯规则、只读当前这句话：不调模型、不读写长期记忆，所以长期记忆开关关闭时同样生效。
    不并入长期记忆注入块——注入块仍只装长期记忆，「关闭时不注入」的口径不变。
    """
    from ..memory import correction_intake

    try:
        return correction_intake.render_turn_directive(prompt)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"本轮指代识别失败，按普通对话处理: {e}")
        return ""


async def _run_intake_then_pre_race(
    intent: Intent,
    prompt: str,
    history: list[dict],
    event_queue: asyncio.Queue,
    memory: MemoryManager,
    *,
    memory_lookup=None,
    owner_id: str | None = None,
) -> AsyncGenerator[dict, None]:
    """先跑 intake agent 校验必填字段，齐了才进 _run_pre_race；缺了就反问。"""
    yield {"type": "agent_start", "agent": "intake"}

    intake_block = await _memory_block(
        memory_lookup, mode="pre_race", extra_text=_intent_text(intent),
        season=intent.season, round_num=intent.round,
    )

    intake_agent = AGENT_FACTORIES["intake"]()
    intake_context = {
        "task": (
            "判断用户是否提供了 pre_race 策略分析所需的 4 个字段（season/round/team/driver）。"
            "按顺序逐一检查，只输出第一个缺失字段的选项。齐了就 ready=true。仅输出 JSON。"
        ),
        "prompt": prompt,
        "history": history,
        "current_intent": {
            "season": intent.season,
            "round": intent.round,
        },
        "memory_block": intake_block,
        "turn_directives": _turn_directives(prompt),
    }
    intake_output = await intake_agent.run(intake_context, None, force_first_tool_call=False)
    yield {"type": "agent_complete", "agent": "intake", "output": intake_output.data}

    data = intake_output.data or {}
    extracted = data.get("extracted") or {}

    # 用 router 已提取的字段做兜底（避免 LLM 漏写）
    if not extracted.get("season") and intent.season:
        extracted["season"] = intent.season
    if not extracted.get("round") and intent.round:
        extracted["round"] = intent.round

    # 代码级兜底提取：用户反问回填的选择就在 prompt 里，LLM 可能漏提
    extracted = await _extract_fields_from_prompt(extracted, prompt)

    # 代码权威判定 — 不依赖 LLM 的 ready/missing 字段
    next_missing = await _compute_next_missing(extracted)

    if next_missing is not None:
        logger.info(f"Intake gate: 缺失字段 ['{next_missing['field']}'], 不进 pre_race")
        yield {
            "type": "clarification_needed",
            "extracted": extracted,
            "missing": [next_missing],
            "message": next_missing.get("prompt_hint", "我需要补充几个信息才能制定策略"),
        }
        return

    # 把 intake 提取的字段填回 intent
    if extracted.get("season"):
        intent.season = int(extracted["season"])
    if extracted.get("round"):
        intent.round = int(extracted["round"])
    intent.team = extracted.get("team")
    intent.driver = extracted.get("driver")
    intent.race_name = extracted.get("race_name")
    memory.working.intent = intent.model_dump()
    logger.info(
        f"Intake gate 通过：season={intent.season}, round={intent.round}, "
        f"team={intent.team}, driver={intent.driver}"
    )

    # 继续完整 pre_race 流程
    async for event in _run_pre_race(intent, prompt, event_queue, memory,
                                    memory_lookup=memory_lookup, owner_id=owner_id):
        yield event


async def _run_pre_race(
    intent: Intent,
    prompt: str,
    event_queue: asyncio.Queue,
    memory: MemoryManager,
    *,
    memory_lookup=None,
    owner_id: str | None = None,
) -> AsyncGenerator[dict, None]:
    """赛前策略分析——完整 4 Agent 流程。"""
    season = intent.season
    round_num = intent.round

    if season is None or round_num is None:
        yield {"type": "error", "message": "请指定比赛。例如：'分析2024摩纳哥大奖赛的策略'"}
        return

    # 新一轮完整分析会重写全部上游输出：先清掉旧结果，避免追问时新旧两站混用
    _reset_analysis_for_new_race(memory, season, round_num)

    # Step 1: 加载数据
    yield {"type": "progress", "step": "loading", "message": f"正在加载 {season} R{round_num} 比赛数据..."}
    race_data = await _load_race_data(season, round_num)
    memory.working.race_data = race_data

    for card in _build_data_cards(race_data):
        yield card

    yield {"type": "progress", "step": "done", "message": "数据加载完成，开始 Agent 分析"}

    # 场次已由 intake 与赛历最终确认，这里重新筛选记忆（M1-3a）
    memory_block = await _memory_block(
        memory_lookup, mode="pre_race", extra_text=_intent_text(intent),
        season=intent.season, round_num=intent.round,
    )
    turn_directives = _turn_directives(prompt)

    # Step 2: Race Context (先跑，为后续 Agent 提供上下文)
    yield {"type": "agent_start", "agent": "race_context", "intermediate": True}
    race_agent = AGENT_FACTORIES["race_context"]()
    target_focus = ""
    if intent.team and intent.driver:
        target_focus = f" 重点针对 {intent.team} 车队的 {intent.driver}。"
    elif intent.team:
        target_focus = f" 重点针对 {intent.team} 车队。"
    elif intent.driver:
        target_focus = f" 重点针对车手 {intent.driver}。"

    race_context = {
        "task": (
            f"分析 {season} 赛季第 {round_num} 站比赛。{target_focus}"
            "请以 JSON 输出（结构化模式），输出会被下游 Agent 解析。"
        ),
        "race_data": race_data,
        "prompt": prompt,
        "target": {"team": intent.team, "driver": intent.driver},
        "memory_block": memory_block,
        "turn_directives": turn_directives,
    }
    rc_output = await race_agent.run(race_context, event_queue, force_first_tool_call=True)
    memory.working.set_agent_output("race_context", rc_output)
    yield {"type": "agent_complete", "agent": "race_context", "output": rc_output.data}
    logger.info(f"Race Context 完成")

    # Step 3: Tire + Competitor 并行
    yield {"type": "agent_start", "agent": "tire_strategist", "intermediate": True}
    yield {"type": "agent_start", "agent": "competitor_analyst", "intermediate": True}

    tire_agent = AGENT_FACTORIES["tire_strategist"]()
    comp_agent = AGENT_FACTORIES["competitor_analyst"]()

    context_for_parallel = {
        "task": f"分析 {season} 赛季第 {round_num} 站比赛的策略。{target_focus}",
        "race_data": race_data,
        "upstream_outputs": {"race_context": rc_output},
        "prompt": prompt,
        "target": {"team": intent.team, "driver": intent.driver},
        "memory_block": memory_block,
        "turn_directives": turn_directives,
    }

    tire_task = tire_agent.run(context_for_parallel, event_queue)
    comp_task = comp_agent.run(context_for_parallel, event_queue)

    tire_output, comp_output = await asyncio.gather(tire_task, comp_task)

    memory.working.set_agent_output("tire_strategist", tire_output)
    memory.working.set_agent_output("competitor_analyst", comp_output)

    yield {"type": "agent_complete", "agent": "tire_strategist", "output": tire_output.data}
    yield {"type": "agent_complete", "agent": "competitor_analyst", "output": comp_output.data}
    logger.info(f"Tire + Competitor 并行完成")

    # guardrails: 轮胎策略
    tire_warnings = guardrails.validate_tire_strategy(tire_output.data or {})
    if tire_warnings:
        logger.warning(f"Guardrails [tire_strategist] {len(tire_warnings)} 条警告: {'; '.join(tire_warnings[:3])}")
        yield {"type": "guardrails_warning", "agent": "tire_strategist", "warnings": tire_warnings}

    # Step 4: Synthesis
    yield {"type": "agent_start", "agent": "synthesis"}
    synth_agent = AGENT_FACTORIES["synthesis"]()
    synth_context = {
        "task": f"基于以下三个分析，给出 {season} 赛季第 {round_num} 站的最终策略建议。{target_focus}",
        "upstream_outputs": {
            "race_context": rc_output,
            "tire_strategist": tire_output,
            "competitor_analyst": comp_output,
        },
        "prompt": prompt,
        "target": {"team": intent.team, "driver": intent.driver},
        "memory_block": memory_block,
        "turn_directives": turn_directives,
    }
    synth_output = await synth_agent.run(synth_context, event_queue)
    memory.working.set_agent_output("synthesis", synth_output)
    memory.working.final_strategy = synth_output.data

    yield {"type": "agent_complete", "agent": "synthesis", "output": synth_output.data}
    yield {"type": "strategy_card", "strategy": synth_output.data}
    logger.info(f"Synthesis 完成")

    # guardrails: 综合策略
    synth_warnings = guardrails.validate_synthesis(synth_output.data or {})
    if synth_warnings:
        logger.warning(f"Guardrails [synthesis] {len(synth_warnings)} 条警告: {'; '.join(synth_warnings[:3])}")
        yield {"type": "guardrails_warning", "agent": "synthesis", "warnings": synth_warnings}

    # Step 5: 保存轨迹
    state = {
        "season": season,
        "round": round_num,
        "race_data": race_data,
        "prompt": prompt,
        "team": intent.team,
        "driver": intent.driver,
    }
    agent_outputs = {
        name: (out.data if hasattr(out, "data") else out)
        for name, out in memory.working.agent_outputs.items()
    }
    trace_id = save_trace(
        mode="pre_race",
        season=season,
        round_num=round_num,
        prompt=prompt,
        state=state,
        agent_outputs=agent_outputs,
        final_prediction=synth_output.data,
        evidence=collect_evidence(rc_output, tire_output, comp_output, synth_output),
        owner_id=owner_id,
    )
    logger.info(f"轨迹已保存: {trace_id}")


async def _resolve_race_from_prompt(season: int, prompt: str) -> dict | None:
    """从 prompt 解析比赛 round：赛道别名优先，其次显式轮次（"第N站"/"R17"/纯数字）。

    以当年真实赛历（jolpica）为准做匹配，修正 router 静态映射或 LLM 猜测
    可能给错的 round（2026 起赛历调整，如新加坡 R18→R17）。
    解析不到返回 None。
    """
    from ..tools.circuit_tools import _resolve_track_key
    from ..tools.team_driver_tools import _lookup_race

    key = _resolve_track_key(prompt)
    if key:
        result = await _lookup_race(season, key)
        if result.get("found") and result.get("round"):
            return result

    m = re.search(r"第\s*(\d+)\s*站|round\s*(\d+)|\b[rR]\s*(\d+)\b", prompt)
    digits = next((g for g in m.groups() if g), None) if m else None
    if digits is None and prompt.strip().isdigit():
        digits = prompt.strip()  # 反问选项回填的纯数字回复
    if digits is not None:
        result = await _lookup_race(season, f"round {digits}")
        if result.get("found") and result.get("round"):
            return result
    return None


async def _latest_completed_race(season: int) -> dict | None:
    """当年赛历中日期 ≤ 今天的最近一站（解析"刚刚/上一场"这类时间指代）。"""
    from datetime import date
    from ..tools.team_driver_tools import _lookup_race

    result = await _lookup_race(season, "")
    schedule = result.get("schedule", [])
    today = date.today().isoformat()
    completed = [r for r in schedule if r.get("date") and r["date"] <= today]
    if not completed:
        return None
    return max(completed, key=lambda r: r["date"])


async def _run_post_race(intent, prompt, event_queue, memory, *, memory_lookup=None,
                       owner_id: str | None = None):
    """赛后复盘——加载实际结果，对比预测。"""
    from .time_context import current_season

    season = intent.season or current_season()
    round_num = intent.round
    race_name = intent.race_name
    logger.info(f"_run_post_race 开始: season={season}, round={round_num}")

    # 赛历权威解析（优先级最高，覆盖 router 可能给错的 round）
    resolved = await _resolve_race_from_prompt(season, prompt)
    if resolved:
        if round_num is not None and round_num != resolved["round"]:
            logger.info(
                f"post_race: router 给 round={round_num}，赛历解析为 "
                f"R{resolved['round']}（{resolved.get('race_name')}），采用赛历"
            )
        round_num = resolved["round"]
        race_name = resolved.get("race_name") or race_name

    # 同会话上一轮比赛继承（如"那实际结果如何"这类追问）
    # 用户点名了某一场但赛历解析不出来时，不能静默沿用上一站 —— 宁可澄清。
    names_race = _prompt_names_race(prompt)
    if round_num is None and names_race:
        logger.info("post_race: prompt 点名了比赛但赛历未解析出轮次，不沿用上一轮，改为澄清")
    elif round_num is None:
        prev_race = memory.get_confirmed_race()
        if prev_race and prev_race["season"] == season:
            round_num = prev_race["round"]
            race_name = race_name or prev_race.get("race_name")
            logger.info(f"post_race: 从会话上下文继承 R{round_num}")

    # "刚刚/最近/上一场" → 最近一场已完赛（点名了具体比赛时不走时间指代）
    if round_num is None and not names_race and any(w in prompt for w in ("刚刚", "最近", "上一场", "最新", "刚结束")):
        recent = await _latest_completed_race(season)
        if recent:
            round_num = recent["round"]
            race_name = recent.get("race_name") or race_name
            logger.info(f"post_race: 时间指代解析为 R{round_num}（{race_name}）")

    if round_num is None:
        next_missing = await _compute_next_missing({"season": season})
        yield {
            "type": "clarification_needed",
            "mode": "post_race",
            "extracted": {"season": season},
            "missing": [next_missing],
            "message": "你想复盘哪一场比赛？",
        }
        return

    # 切站时清掉上一站的分析结果，避免后续追问引用上一站的进站窗口
    _clear_analysis_if_switched(memory, season, round_num)

    # 更新会话上下文，供后续追问继承
    intent.season = season
    intent.round = round_num
    intent.race_name = race_name
    memory.working.intent = intent.model_dump()

    label = f"{season} {race_name} (R{round_num})" if race_name else f"{season} R{round_num}"
    yield {"type": "progress", "step": "loading", "message": f"正在加载 {label} 实际比赛结果..."}

    # 加载实际结果
    from ..tools.strategy_tools import _load_actual_race_result

    try:
        actual = await _load_actual_race_result(season, round_num)
    except Exception as e:
        logger.error(f"_load_actual_race_result 异常: {e}", exc_info=True)
        yield {"type": "error", "message": f"加载比赛结果异常: {e}"}
        return

    if "error" in actual:
        logger.warning(f"加载比赛结果失败: {actual['error']}")
        yield {"type": "error", "message": actual["error"]}
        return

    results = actual.get("results", [])
    logger.info(f"成功加载 {season} R{round_num} 比赛结果: {len(results)} 位车手")
    yield {"type": "progress", "step": "done", "message": f"已加载 {len(results)} 位车手的成绩"}

    # 查找本人的预测轨迹（按归属隔离；无归属的评测轨迹与旧轨迹不算个人预测）
    from ..memory.trace_store import list_traces_for_owner, load_trace_for_owner
    traces = list_traces_for_owner(owner_id, season)
    matching = [t for t in traces if t.get("round") == round_num]

    trace = load_trace_for_owner(matching[0]["trace_id"], owner_id) if matching else None
    if trace:
        prediction = trace.get("final_prediction", {}) or {}
        trace_id = trace.get("trace_id") or matching[0]["trace_id"]
        logger.info(f"找到本人的历史预测: {trace_id}")
    else:
        prediction = {}
        trace_id = None
        logger.info(f"未找到 {season} R{round_num} 的本人历史预测")

    # 构建对比数据
    comparison = {
        "season": season,
        "round": round_num,
        "actual": actual,
        "prediction": prediction,
        "has_prediction": bool(prediction),
    }

    # 如果之前有预测，计算奖励并回填
    if trace_id and prediction:
        target_driver = (trace.get("state") or {}).get("driver", "") if trace else ""
        reward = _compute_reward(prediction, actual, target_driver=target_driver)
        from ..memory.trace_store import backfill_outcome
        # 回填同样校验归属：只写本人的轨迹
        written = backfill_outcome(trace_id, actual, reward, owner_id)
        if written:
            comparison["reward"] = reward
            comparison["trace_id"] = trace_id
        else:
            logger.warning(f"轨迹 {trace_id} 归属不符，未回填")

    yield {"type": "comparison_card", "comparison": comparison}

    # 生成文本总结（无论是否有预测都给用户一个文字回答）
    yield {"type": "agent_start", "agent": "synthesis"}
    summary_agent = AGENT_FACTORIES["synthesis"]()
    if prediction:
        task = (
            f"用户复盘 {season} 赛季第 {round_num} 站比赛。\n\n"
            f"已加载实际结果（前 5 名）:\n"
            + "\n".join(f"- P{r['position']} {r['driver']}" for r in results[:5])
            + "\n\n"
            f"Agent 之前的预测:\n{json.dumps(prediction, ensure_ascii=False, indent=2)}\n\n"
            "请简要复盘：预测中正确的部分、错误的部分、关键差异原因。用中文回答，200字以内。"
        )
    else:
        task = (
            f"用户复盘 {season} 赛季第 {round_num} 站比赛。\n\n"
            f"实际结果（前 5 名）:\n"
            + "\n".join(f"- P{r['position']} {r['driver']}" for r in results[:5])
            + "\n\n"
            "提示：系统中没有这场比赛的历史 Agent 预测可供对比。\n"
            "请简要介绍这场比赛的实际结果亮点，并建议用户先进行赛前预测再来复盘。"
            "用中文回答，200字以内。"
        )
    # 轮次已由赛历解析最终确认，这里重新筛选记忆（M1-3a）
    memory_block = await _memory_block(
        memory_lookup, mode="post_race", extra_text=_intent_text(intent),
        season=season, round_num=round_num,
    )
    summary_context = {"task": task, "prompt": prompt, "memory_block": memory_block,
                       "turn_directives": _turn_directives(prompt)}
    summary_output = await summary_agent.run(summary_context, event_queue)
    # 复盘总结不写进工作记忆的 agent_outputs：否则后续追问会把复盘文字当成上一轮的策略分析
    yield {"type": "agent_complete", "agent": "synthesis", "output": summary_output.data}

    logger.info(f"Post-race 复盘完成: {season} R{round_num}")


def _match_result_driver(results: list[dict], target: str) -> dict | None:
    """在比赛结果里定位目标车手，逐级放宽匹配。

    数据源口径不一致：Jolpica / 本地名单给 "Andrea Kimi Antonelli"，
    OpenF1 给 "Kimi Antonelli"，只比全名会匹配失败并回退到"与冠军对比"。
    轨迹里也可能是中文名（"诺里斯"），先过本地车手别名表换成规范名再比。
    每个候选名按 精确全名 → 车手代码 → 姓氏 → 互相包含 逐级放宽。
    """
    def _n(value) -> str:
        return re.sub(r"[^a-z]", "", str(value or "").lower())

    def _last(value) -> str:
        parts = [p for p in str(value or "").strip().split() if p]
        return _n(parts[-1]) if parts else ""

    if not results:
        return None

    candidates = [str(target or "")]
    try:
        from ..tools.team_driver_tools import _resolve_driver
        canonical = _resolve_driver(str(target or ""))
        if canonical and canonical not in candidates:
            candidates.append(canonical)
    except Exception:  # noqa: BLE001
        pass

    for raw in candidates:
        t = _n(raw)
        if not t:
            continue
        tiers = (
            lambda e: _n(e.get("driver")) == t,
            lambda e: _n(e.get("driver_code")) == t,
            lambda e: bool(_last(e.get("driver"))) and _last(e.get("driver")) == t,
            lambda e: any(c and (c in t or t in c) for c in (_n(e.get("driver")), _n(e.get("driver_code")))),
        )
        for matcher in tiers:
            hit = next((e for e in results if matcher(e)), None)
            if hit is not None:
                return hit
    return None


def _compute_reward(prediction: dict, actual: dict, target_driver: str = "") -> float:
    """4 维度奖励规则（对比对象为预测的目标车手）：

    冠军预测正确  +1.0（预测目标车手 P1 完赛，且其确实夺冠）
    策略类型匹配  +0.5（停站次数与目标车手实际策略一致）
    进站窗口匹配  +0.3（实际进站每命中窗口一次额外 +0.1，上限 0.5）
    名次偏差惩罚  -0.2 × |预测名次 - 目标车手实际名次|（下限 -1.0）

    若无法在实际结果中匹配到目标车手（如轨迹里是中文名），
    回退为与冠军对比（与历史行为一致）。
    """
    import re

    reward = 0.0
    pred_strategy_text = prediction.get("recommended_strategy", "") or ""
    pred_position_raw = str(prediction.get("predicted_position", "") or "")

    results = actual.get("results", [])
    strategies = actual.get("strategies", {})
    if not results:
        return 0.0

    # ---- 解析预测名次（兼容 "P2（最佳P1，最差P4）" 等格式）----
    m = re.search(r"P(\d+)", pred_position_raw)
    pred_pos = int(m.group(1)) if m else 0

    # ---- 定位对比对象：目标车手，匹配不到则回退到冠军 ----
    target_entry = _match_result_driver(results, target_driver)
    if target_entry is None:
        target_entry = results[0]  # 回退：与冠军对比

    target_code = target_entry.get("driver_code", "")
    target_actual_pos = target_entry.get("position", 99)

    # ---- 1. 冠军预测 +1.0（目标车手确实是冠军才算）----
    if pred_pos == 1 and target_entry is results[0]:
        reward += 1.0

    # ---- 2. 策略类型匹配 +0.5（与目标车手实际策略对比）----
    pred_stop_type = ""
    if "一停" in pred_strategy_text:
        pred_stop_type = "一停"
    elif "二停" in pred_strategy_text:
        pred_stop_type = "二停"
    elif "三停" in pred_strategy_text:
        pred_stop_type = "三停"

    target_strategy = strategies.get(target_code) if target_code and strategies else None
    if target_strategy and pred_stop_type:
        if target_strategy.get("strategy") == pred_stop_type:
            reward += 0.5

    # ---- 3. 进站窗口匹配 +0.3~0.5（兼容 dict 格式的多停窗口）----
    pit_window_value = prediction.get("pit_window", "")
    window_texts = (
        list(pit_window_value.values()) if isinstance(pit_window_value, dict) else [pit_window_value]
    )
    pit_windows = [w for w in (_parse_pit_window(t) for t in window_texts) if w]

    if pit_windows and target_strategy:
        pit_laps = target_strategy.get("pit_laps", [])
        hits = sum(
            1 for lap in pit_laps
            if any(start <= lap <= end for start, end in pit_windows)
        )
        if hits > 0:
            reward += min(0.3 + 0.1 * hits, 0.5)

    # ---- 4. 名次偏差惩罚（与目标车手实际名次对比）----
    if pred_pos > 0 and isinstance(target_actual_pos, int) and 1 <= target_actual_pos <= 20:
        delta = abs(pred_pos - target_actual_pos)
        reward += max(-1.0, -0.2 * delta)

    return round(reward, 2)


def _parse_pit_window(text: str) -> tuple[int, int] | None:
    """从中文 pit window 文本中提取 (start, end) 圈数。

    Examples:
        "第20-26圈"  → (20, 26)
        "第15圈"     → (15, 15)
        "第30-35"    → (30, 35)
    """
    import re

    # 处理 None 或非字符串输入
    if text is None:
        return None

    # 转换为字符串
    text = str(text).strip()

    if not text or not isinstance(text, str):
        return None

    match = re.search(r"(\d+)\s*[-–—到至]\s*(\d+)", text)
    if match:
        return (int(match.group(1)), int(match.group(2)))
    match = re.search(r"(\d+)", text)
    if match:
        lap = int(match.group(1))
        return (lap, lap)
    return None


async def _run_follow_up(intent, prompt, event_queue, memory, *, memory_lookup=None,
                        history=None, season=None, round_num=None):
    """多轮追问——保留上下文，仅运行 Synthesis。"""
    upstream = memory.working.get_agent_outputs()
    if not upstream:
        yield {"type": "error", "message": "没有上下文，请先进行一次完整的策略分析"}
        return

    yield {"type": "agent_start", "agent": "synthesis"}
    synth_agent = AGENT_FACTORIES["synthesis"]()
    # 追问按已确认的分析对象检索，并沿用历史里的实体（M1-3b）；
    # 赛季与轮次由 handle_prompt 按「router 优先、没有再用已确认比赛」算好（M1-3f）
    race = memory.get_confirmed_race() or {}
    memory_block = await _memory_block(
        memory_lookup, mode="follow_up",
        extra_text=" ".join(str(x) for x in (race.get("team"), race.get("driver"), race.get("race_name")) if x),
        season=season if season is not None else race.get("season"),
        round_num=round_num if round_num is not None else race.get("round"),
    )
    synth_context = {
        "task": f"基于之前的分析，回答用户的追问",
        "upstream_outputs": upstream,
        "prompt": prompt,
        "memory_block": memory_block,
        "turn_directives": _turn_directives(prompt),
    }
    synth_output = await synth_agent.run(synth_context, event_queue)
    memory.working.set_agent_output("synthesis", synth_output)

    yield {"type": "agent_complete", "agent": "synthesis", "output": synth_output.data}
    yield {"type": "strategy_card", "strategy": synth_output.data}


async def _run_quick(
    prompt,
    event_queue,
    memory,
    force_tool: bool = False,
    history: list[dict] | None = None,
    degraded_context: bool = False,
    memory_lookup=None,
    mode: str = "quick_question",
    season=None,
    round_num=None,
):
    """快速回答——单 Agent。

    Args:
        force_tool: True 表示问的是具体赛道（track_info），强制 Agent 先调用工具；
                   False 表示通用 F1 知识问答（quick_question），Agent 自由决定是否调工具。
        history: 前端传入的最近 N 轮对话历史，用于保持上下文（如"帮我搜索"指代上一轮话题）。
        degraded_context: True 表示上一轮的结构化分析结果已不在（重启/会话切换），
                   只能依据历史回答，禁止编造历史里没有的分析数据。
    """
    # quick_question 不是"赛道分析"，给前端一个展示用 label 覆盖徽章文案（track_info 保持默认）
    start_event: dict = {"type": "agent_start", "agent": "race_context"}
    if not force_tool:
        start_event["label"] = "F1 专家"
    yield start_event
    agent = AGENT_FACTORIES["race_context"]()
    if force_tool:
        task = (
            "用户在询问具体赛道或当前赛季的赛事信息。按 IRON RULE 判断："
            "提到具体赛道名（如「介绍摩纳哥」）→ 规则 A，直接调 get_circuit_profile；"
            "提到「下一场/本周末/上一场」等时效性比赛询问 → 规则 C1，**先调 lookup_race(season, '') 拿赛历**，"
            "按 date 字段对比注入的当前日期找出对应那场，再调 get_circuit_profile 拿赛道详情。"
            "禁止根据训练记忆猜测哪场是下一场——必须基于工具数据。"
            "用清晰的中文 Markdown 回答（不要 JSON）。"
        )
    else:
        task = (
            "用户在问 F1 知识。按 IRON RULE 判断："
            "定义/规则/概念 → 规则 B 直接答；"
            "「下一场/本周末」类赛历问题 → 规则 C1，先调 lookup_race 再 get_circuit_profile；"
            "「积分榜/规则变化/转会动态」类非赛历时效问题 → 规则 C2 调 web_search；"
            "如果之前轮对话已经提到具体话题且用户说「帮我搜索」「就搜这个」，请结合上文话题构造搜索词，不要要求用户重复说明。"
            "用清晰的中文 Markdown 回答，不要使用 JSON 格式。"
        )
    if degraded_context:
        task += (
            " 注意：上一轮的结构化策略分析结果已不在（服务重启或会话切换）。"
            "只能依据对话历史回答；历史里没有的数据不要编造，"
            "信息不足就直说，并建议用户重新做一次赛前分析。"
        )
    # 独立快问只用当前这句话匹配实体，不因历史提及而注入无关记忆（M1-3b）；
    # 但要带上已确认的赛季/轮次，否则用户已经说了年份还反过来要求澄清（M1-3f）
    memory_block = await _memory_block(
        memory_lookup, mode=mode, season=season, round_num=round_num,
    )
    context = {"task": task, "prompt": prompt, "history": history or [], "memory_block": memory_block,
               "turn_directives": _turn_directives(prompt)}
    output = await agent.run(context, event_queue, force_first_tool_call=force_tool)
    # 快问答案不写进工作记忆的 agent_outputs：否则会覆盖上一轮赛前分析的上游输出，
    # 让随后的追问拿问答文字当比赛分析用。答案本身已持久化在会话消息里。
    yield {"type": "agent_complete", "agent": "race_context", "output": output.data}


_END_SENTINEL = {"__end__": True}


async def _drain_with(inner_gen, event_queue: asyncio.Queue):
    """并发消费 inner_gen 的 yield 和 event_queue 中的流式事件。

    把 inner 改造成往同一个 queue 投递（与 BaseAgent 共用），
    统一以 queue 为驱动，按时间顺序发到 SSE 流。
    任何 inner 抛出的异常会在主循环中重新抛出，不再静默吞掉。
    """
    producer_exc: list[BaseException] = []

    async def producer():
        try:
            async for ev in inner_gen:
                await event_queue.put(ev)
        except BaseException as e:
            producer_exc.append(e)
            logger.error(f"_drain_with producer 异常: {e}", exc_info=True)
        finally:
            await event_queue.put(_END_SENTINEL)

    task = asyncio.create_task(producer())
    try:
        while True:
            ev = await event_queue.get()
            if ev is _END_SENTINEL:
                # 把队列中残留事件全部排出
                while not event_queue.empty():
                    extra = event_queue.get_nowait()
                    if extra is not _END_SENTINEL:
                        yield extra
                # 如果 producer 抛过异常，重新抛出
                if producer_exc:
                    raise producer_exc[0]
                return
            yield ev
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, BaseException):
                pass


# ---- 辅助函数 ----

def _routing_message(intent: Intent) -> str:
    """生成路由识别消息。"""
    match intent.mode:
        case "pre_race":
            # season/round 可能为空（pre_race 的 season 交给 intake 补全），不要拼出 "None 赛季"
            parts = []
            if intent.season:
                parts.append(f"{intent.season} 赛季")
            if intent.round:
                parts.append(f"第 {intent.round} 站")
            return f"识别为：赛前策略分析 · {' '.join(parts)}" if parts else "识别为：赛前策略分析"
        case "post_race":
            return "识别为：赛后复盘对比"
        case "track_info":
            return "识别为：赛道信息查询"
        case "quick_question":
            return "识别为：F1 问答"
        case "off_topic":
            return "识别为：非 F1 问题"
        case "greeting":
            return _GREETING_LABELS.get(intent.params.get("kind", "hello"), "识别为：问候")

        case "follow_up":
            return "识别为：追问"
        case _:
            return f"识别为：{intent.mode}"


async def _load_practice_data(season: int, round_num: int) -> tuple[dict, dict]:
    """加载练习赛天气 + 长距离数据（OpenF1，无需凭证）。

    冲刺周末没有 FP2/FP3，get_session_key 返回 None 时跳过。
    """
    from ..data import openf1_client

    weather: dict = {}
    longruns: dict = {}
    for st in ("FP1", "FP2", "FP3"):
        try:
            session_key = await openf1_client.get_session_key(season, round_num, st)
            if session_key is None:
                continue
            session_weather = await openf1_client.get_weather_data(session_key)
            if session_weather:
                weather[st] = session_weather
            runs = await openf1_client.get_practice_longruns(session_key)
            if runs:
                longruns[st] = runs
        except Exception as e:  # noqa: BLE001
            logger.warning(f"练习赛数据加载失败 {season} R{round_num} {st}: {e}")
    return weather, longruns


async def _load_race_data(season: int, round_num: int) -> dict:
    """加载比赛数据（赛道 + 天气 + 排位 + 长距离）。"""
    from ..data import jolpica_client

    data = {}

    # 赛道信息
    try:
        circuit = await jolpica_client.get_circuit_info(season, round_num)
        data["circuit"] = circuit
    except Exception as e:
        logger.warning(f"赛道信息加载失败: {e}")

    # 天气 + 练习赛长距离（OpenF1 异步 HTTP，无需凭证）
    weather, longruns = await _load_practice_data(season, round_num)
    if weather:
        data["weather"] = weather
    if longruns:
        data["practice_longruns"] = longruns

    # 排位赛
    try:
        qualifying = await jolpica_client.get_qualifying_results(season, round_num)
        data["qualifying"] = qualifying[:10] if qualifying else []
    except Exception as e:
        logger.warning(f"排位赛数据加载失败: {e}")

    return data


def _build_data_cards(race_data: dict) -> list[dict]:
    """将比赛数据转换为前端数据卡片事件。"""
    cards = []

    # 赛道卡片
    circuit = race_data.get("circuit", {})
    if circuit:
        cards.append({
            "type": "data_card",
            "card_type": "track",
            "data": {
                "name": circuit.get("circuitName", "未知赛道"),
                "locality": circuit.get("Location", {}).get("locality", ""),
                "country": circuit.get("Location", {}).get("country", ""),
            },
        })

    # 天气卡片
    weather = race_data.get("weather", {})
    if weather:
        # 取最后可用的练习赛天气
        last = list(weather.values())[-1]
        cards.append({
            "type": "data_card",
            "card_type": "weather",
            "data": {
                "air_temp_c": last.get("air_temp"),
                "track_temp_c": last.get("track_temp"),
                "humidity_pct": last.get("humidity"),
                "rainfall": last.get("rainfall", False),
                "wind_speed_kmh": last.get("wind_speed"),
                "sessions": list(weather.keys()),
            },
        })

    # 排位赛卡片
    qualifying = race_data.get("qualifying", [])
    if qualifying:
        results = []
        for r in qualifying[:5]:
            results.append({
                "position": int(r.get("position", 0)),
                "driver": f"{r['Driver']['givenName']} {r['Driver']['familyName']}",
                "team": r.get("Constructor", {}).get("name", ""),
                "q3_time": r.get("Q3", r.get("Q2", r.get("Q1", ""))),
            })
        cards.append({
            "type": "data_card",
            "card_type": "qualifying",
            "data": {"results": results},
        })

    # 练习赛卡片（简化为摘要）
    longruns = race_data.get("practice_longruns", {})
    if longruns:
        # 取长距离数据最全的那节，而不是最后一节：
        # FP3 通常是排位模拟、长距离很少（实测常只有 1 位车手），FP2 才是长距离主战场
        session, runs = max(longruns.items(), key=lambda kv: len(kv[1]))
        driver_count = len(runs)
        cards.append({
            "type": "data_card",
            "card_type": "practice",
            "data": {
                "session": session,
                "drivers_analyzed": driver_count,
                "summary": f"{driver_count} 位车手有长距离数据",
            },
        })

    return cards