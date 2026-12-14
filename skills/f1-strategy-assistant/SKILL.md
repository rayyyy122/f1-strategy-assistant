---
name: f1-strategy-assistant
description: F1 策略助手项目上下文沉淀。当用户在该项目中提问、修改代码、调试 bug，或提到 F1 策略助手、race_context Agent、orchestrator、ChatWindow、session_store、OpenF1 等本项目特定术语时，必须使用此 skill 加载项目背景，避免重新探索。
type: prompt
whenToUse: 在 F1 策略助手项目（/Users/ray/Desktop/f1-strategy-assistant）中处理任何任务时自动加载，包括代码修改、调试、架构决策、新功能实现、部署运维、恢复进度。
---

# F1 策略助手 — 项目上下文

> 位置：仓库根 `skills/f1-strategy-assistant/SKILL.md` —— **通用 skill 目录**，与具体 agent 工具解耦。
> 任何 agent 都可以直接修改本文件；改完请保持与代码一致，并在文末「最近变更」追加一条。
> 严禁在本文件、日志或对话里写入任何密钥值，只写变量名、长度或指纹。

## 项目定位

多 Agent 对话式 F1 策略分析助手。前端是 ChatGPT/Claude.ai 风格的对话框，后端用多个 LLM Agent 协作分析 F1 比赛策略。已能用，仍在迭代防幻觉、可视化、UX。

## 技术栈

| 层 | 选择 |
|---|---|
| 后端 | Python 3.13 + FastAPI + uvicorn + OpenAI SDK（指向 DeepSeek） |
| Agent | 自研 BaseAgent + tool calling，**不用** LangChain / Anthropic SDK |
| 数据 | OpenF1（天气 / 练习赛长距离 / 正赛结果）+ Jolpica（赛历与比赛日期）+ 内置赛道知识库；**FastF1 已整体移除** |
| 存储 | JSON 文件（sessions / traces，在 `data/`，已 gitignore） |
| 前端 | React 18 + Vite + Tailwind v4 + lucide-react + react-markdown |
| LLM | `deepseek-chat`（默认）+ `deepseek-reasoner`（可切换） |
| 部署 | 前端 Cloudflare Pages（含 Pages Function 代理）；后端跑在**当前 Mac**（LaunchAgent + cloudflared 命名隧道） |

## 运行形态（线上）

- **线上后端就是这台 Mac**，不是 VPS：`~/Library/LaunchAgents/f1-backend.plist`，WorkingDirectory = 仓库根，只设 `PYTHONPATH`；Python 用服务专用 venv `~/.venvs/f1-strategy-assistant/bin/python`。
- cloudflared 以系统服务常驻：`/opt/homebrew/bin/cloudflared tunnel run --token-file /Library/Application Support/com.cloudflare.cloudflared/token`，隧道名 `f1-assistant`。
- 公网 API：`https://api.fi-strategy-assistant-website.website` → 隧道 → `127.0.0.1:8000`。
- 前端：`https://fi-strategy-assistant-website.website`（Cloudflare Pages，push `main` 自动构建）。
  - Build command：`cd frontend && npm install && npm run build`；Build output：`frontend/dist`。
  - **Pages 的 Root directory 是仓库根**（所以 `functions/` 必须放在仓库根，放 `frontend/` 下会被忽略）。
- 另一台 MacBook 的后端与 cloudflared 已停止（2026-12-11 复核 + 用户确认，见 `MIGRATION_STATUS.md`）。

## 密钥与鉴权

- **浏览器不持有任何密钥**。前端请求同源 `/api/*`，由 Pages Function 在服务端注入 `X-API-Key`；仓库与前端 bundle 都不含 key。
- Cloudflare Pages 环境变量（Settings → Environment variables，Production，**加密**）：
  - `FRONTEND_API_KEY`（必填）：与后端 `.env` 里的值一致；缺失时 Function 返回 500。
  - `ORIGIN_API`（可选）：上游源站，默认 `https://api.fi-strategy-assistant-website.website`。
- `functions/api/[[path]].ts` 的行为：只透传 `X-Client-Id` / `Content-Type`，**丢弃**浏览器带来的 `X-API-Key` / `Cookie` / `Origin`；方法白名单 GET / POST / PATCH / DELETE（其余 405）；SSE 流式透传（不缓冲、不带 `Content-Length`）；响应只保留 `Content-Type` / `Cache-Control`。
- 后端 `backend/main.py` 的 `FRONTEND_API_KEY` 支持**逗号分隔多把 key**（`_valid_api_keys()`），用于零停机轮换。
- 轮换流程：后端 `.env` 先写 `旧,新` 并重启 → 改 Cloudflare 变量 → **触发一次全新部署** → 验证代理 200 → 后端收敛为只认新 key → 确认旧 key 401。
- **坑**：Cloudflare Pages 改环境变量后，Deployments 里的 “Retry deployment” **不会**带上新值，必须产生一次新部署（推一个空提交最省事）。
- 代理端点仍然公开：`/api/chat` 任何人可调用。**隐藏 key ≠ 防刷 token** → 已加 Cloudflare WAF 限流，见下方「限流」一节。
- 本地开发时由 `frontend/vite.config.ts` 的 dev server 代理 `/api` → `localhost:8000` 并从仓库根 `.env` 注入 key。

## 限流（Cloudflare WAF，2026-12-14 起生效）

- 位置：Cloudflare Dashboard → 站点 `fi-strategy-assistant-website.website` → Security → WAF → Rate limiting rules，规则名 `chat-rate-limit`。
- 规则：`URI Path equals /api/chat`；计数维度 **IP**；**10 秒内超过 3 次** → **Block**（默认响应码 **429**，响应体 `error code: 1015`，带 `retry-after`）；封禁时长 **10 秒**。
- 规则按 Path 匹配，**同时覆盖前端域名与 `api.` 后端域名**；被拦的请求在 Cloudflare 边缘直接返回，**不会打到后端、不烧 token**。
- 已验证（2026-12-14）：正常请求 200 + SSE；10 秒内连发 8 次 → 前 3 个放行（后端回 422 校验错误，证明确实到达源站）、第 4–8 个 429；封禁期间 `/api/traces`、`/api/health` 仍 200；15 秒后恢复 200。
- **Free 套餐限制**（决定了当前配置）：只有 1 条规则；表达式字段仅 Path / Verified Bot（没有 Host、Method、Source IP）；计数周期与封禁时长固定 10 秒；不支持自定义计数表达式。
- **仍存在的局限**：
  - 持续上限约 18 次/分钟/IP，压得住突发、压不住持续脚本；要更严需在 Pages Function 或后端按 `CF-Connecting-IP` 做分钟级限流。
  - 计数按 colo 分离（同一地理区域的 colo 共享），跨区域并发会高于阈值。
  - 同一 NAT IP 多人共用会误伤，需要时把阈值调到 5。
- 排查提示：看到 429 + `error code: 1015` + `server: cloudflare` 就是 WAF 拦的，不是后端；自测时用 `cf-ray` 确认请求落在同一 colo，否则计数不共享会误判。

## 环境变量（.env，已 gitignore）

```bash
DEEPSEEK_API_KEY=...        # 必需；驱动 LLM 调用与 Search/Fetch API
DEEPSEEK_BASE_URL=https://api.deepseek.com/v1   # 可选，默认即此
DEEPSEEK_MODEL=deepseek-chat                    # 可选
FRONTEND_API_KEY=...        # 后端鉴权；可逗号分隔多把；留空则不校验
BRAVE_SEARCH_API_KEY=...    # 可选
LOG_LEVEL=INFO              # 可选
```

当前本机 `.env` 实际只有 `DEEPSEEK_API_KEY` 与 `FRONTEND_API_KEY` 两个键。

## API 端点

`/api/health`、`/api/sessions`（GET / POST）、`/api/sessions/{id}`（GET / PATCH / DELETE）、`/api/sessions/{id}/feedback`、`/api/feedback/stats`、`/api/traces`（GET）、`/api/chat`（POST，SSE）。

除 `/api/health` 外都需要 `X-API-Key`；线上由 Pages Function 注入。

## 关键文件地图

```
backend/
├── main.py                        # FastAPI 入口 + SSE + sessions/traces API + 多 key 鉴权
├── config.py                      # 环境变量、路径（无 FastF1 配置）
├── llm_client.py                  # OpenAI SDK → DeepSeek
├── agents/
│   ├── base.py                    # BaseAgent 核心循环（tool use + streaming）
│   ├── race_context.py            # 赛道+天气+历史；输出 weather_assessment
│   ├── tire_strategist.py         # 轮胎退化分析
│   ├── competitor_analyst.py      # 对手分析
│   ├── synthesis.py               # 汇总（JSON 输出含 weather_assessment）
│   └── intake.py                  # 赛前追问补全车队/车手/轮次（含车队别名表）
├── data/
│   ├── openf1_client.py           # OpenF1 封装：meeting/session 解析、天气、长距离、正赛结果
│   └── jolpica_client.py          # 赛历与比赛日期
├── tools/
│   ├── registry.py                # ToolRegistry 全局单例
│   ├── circuit_tools.py           # 赛道知识库 + 别名表 + found 标志
│   ├── team_driver_tools.py       # 车队/车手解析（含中文名）
│   ├── tire_tools.py / session_tools.py / weather_tools.py / strategy_tools.py
│   └── web_tools.py               # DeepSeek Search/Fetch 优先 + 本地兜底 + 错误分级
├── harness/
│   ├── orchestrator.py            # handle_prompt + mode 分发 + 数据加载（路由结果只写日志）
│   ├── router.py                  # 问候前置 + 关键词 + LLM（temperature=0）
│   ├── logger.py                  # 双写 stdout+文件，含 token_tracker
│   └── retry.py / guardrails.py / time_context.py
├── memory/                        # session_store / manager / trace_store（JSON）
├── models/schemas.py              # Pydantic 输出契约（含 SynthesisOutput.weather_assessment）
├── rl/                            # action_extractor / state_extractor / dataset_builder / train
├── eval/consistency.py + fixtures # 自洽分评估
└── scripts/                       # generate_traces / backfill_traces / consistency_eval / validate_traces

functions/api/[[path]].ts         # Cloudflare Pages Function：同源 /api 代理 + 注入 key

frontend/
├── vite.config.ts                 # dev server 代理 /api 并注入 key
└── src/
    ├── App.tsx                    # Sidebar + 主区域
    ├── components/                # ChatWindow / MessageBubble / AgentThinkingBlock /
    │                              # StrategyCard / ComparisonCard / DataCard / ClarificationCard /
    │                              # Sidebar / SuggestedPrompts / F1Badges
    ├── hooks/useSSE.ts
    ├── types/index.ts             # SSEEvent 定义
    └── utils/api.ts + f1Theme.ts  # API_BASE 默认同源 /api，无 key
```

## 模式（router → orchestrator）

| mode | 触发 | 流程 |
|---|---|---|
| `pre_race` | "分析 X 站策略" | intake 补全 → 加载数据 → race_context → tire+competitor 并行 → synthesis → strategy_card |
| `post_race` | "复盘 X 站" | 赛历解析比赛 → 加载实际结果 → comparison_card → synthesis 文字总结 |
| `track_info` | "介绍 X 赛道" | 单跑 race_context（force_tool=True） |
| `quick_question` | "什么是 DRS" | 单跑 race_context（force_tool=False） |
| `follow_up` | "如果安全车呢" | 仅 synthesis，复用 working memory |
| `off_topic` | "红烧肉怎么做" | 路由层短路，固定话术拒答（判定要保守，沾边就算 quick_question） |
| `greeting` | "你好" / "你能做什么" / "谢谢" / "再见" | router Step 0 确定性短路，固定话术（`params.kind` = hello / capability / thanks / farewell），**零 LLM** |

- 路由顺序：**Step 0 纯问候**（`_greeting_kind`，归一化后整句锚定）→ Step 1 关键词（命中 ≥2 个词）→ Step 2 LLM（非 reasoner 模型固定 `temperature=0`）。
- **`routing` 事件已下线**：识别结果不再下发给前端，只写后台日志（`Router → 识别为：…`）。排查路由问题看 `~/Library/Logs/f1-backend.log`。
## 已踩过的坑（别再犯）

### Agent / 编排
- `asyncio.Queue.put_nowait` 在 `to_thread` 工作线程里不安全 → 用 `loop.call_soon_threadsafe`（`agents/base.py`）。
- `_drain_with` 的 producer task 异常被静默吞掉 → producer 存 exception，主循环看到 END_SENTINEL 后 raise（`harness/orchestrator.py`）。
- Agent 拿不到工具数据时**幻觉** → 工具返回 `{"found": false}` + IRON RULE prompt + `tool_choice="required"` 强制首轮。
- `force_first_tool_call` 设为 config 全局 → 改成 per-call 参数，由 orchestrator 按 mode 传入。
- 无关问题白烧 token → router 加 `off_topic` mode，orchestrator 短路固定话术。
- intake 反问回填后循环问同一字段 → `_extract_fields_from_prompt` 代码级兜底，已确认字段不覆盖。
- intake 车队别名：规范名匹配要**按命中写法长度排序**，否则 "小红牛" 会先命中 "红牛" 误判成 Red Bull Racing；英文别名要求词边界。
- quick_question 徽章误标 → `agent_start` 事件带 `label` 字段做展示层覆盖。
- 车手名口径：比较实际名次用 `_match_result_driver`（全名 → 车手代码 → 姓氏 → 互相包含，先过 `_resolve_driver` 处理中文名），不要自己写 `in` 判断。
- 练习赛卡片要显示**车手最多的那节**（`max(longruns.items(), key=len)`），不是最后一节。
- `weather_assessment` 由 `race_context` 输出、`synthesis` 必须原样带上（schema 已声明），不要让 synthesis 现编。
- 纯问候没有专门 mode 时会在 `off_topic`（生硬拒绝）和 `quick_question`（为一句"你好"跑完整 agent、烧 token）之间**随机漂移** → 已有确定性 `greeting` 前置短路。
- 问候匹配必须**整句锚定**（归一化后 `^...$`），否则 "你好，帮我分析摩纳哥" 会被吞掉；归一化会去掉空白/标点/emoji 再比对。
- router 的 LLM 分类固定 `temperature=0`（模型名含 `reasoner` 时跳过，因为不支持该参数），避免同一输入判定漂移。
- 前端 `ChatWindow.handleEvent` 的 `switch` **没有 default 分支**：增删 SSE 事件类型时前后端任意顺序部署都安全（未知事件静默忽略），但 `types/index.ts` 的 `SSEEvent` 要同步。
- 前端历史消息的 role 是 `"agent"`（`ChatWindow.tsx` 原样透传），OpenAI/DeepSeek 协议只认 `assistant` → **router Step 2 必须像 `agents/base.py` 一样归一化**，否则任何多轮追问都会 422 并静默降级成 `quick_question`（post_race / follow_up 的 season+round 继承整段不执行）。
- **工具 schema 的 `required` 必须与函数签名一致**：签名里没有默认值的参数必须出现在 `required`，否则模型按 schema 省略参数时 `registry.execute` 直接 `TypeError`（`lookup_race` 的 `query` 曾因此崩过）。新增工具后跑一次全量审计。
- **从历史继承 season/round 必须先扫 user 消息再扫 assistant**：助手的长分析文本里常夹带无关年份（如「单圈纪录 1:12.909（Hamilton, 2021）」），先扫 assistant 会把 post_race 的赛季继承错（`_extract_season_round_from_history`）。
- `memory.working.intent` 在 `handle_prompt` 分发前就被**本轮** intent 覆盖，所以 `_run_post_race` 里「同会话上一轮比赛继承」读到的是本轮 intent，等于没有继承；round 只能靠 router 给（LLM 猜或静态映射）或 prompt 里的赛道名走赛历权威解析。

### 数据源
- **FastF1 已移除**：3.9 / 3.10 在无 F1TV 付费订阅 token 时所有 session 加载失败（`DataNotLoadedError`），配置绕不过去；`requirements.txt` 里也没有 fastf1 / pandas。
- OpenF1 2026 赛历有坑：Jolpica 只有 23 轮（Bahrain / Saudi 取消），R16 改期到马来西亚但 OpenF1 的 `country_name` 仍写 Bahrain → **必须用 Jolpica 比赛日期在 ±5 天内匹配 meeting**，并跳过 testing / 取消场次。
- OpenF1 的 `laps.compound` / `tyre_life` 为空、`pit.stop_duration` 多数为 None → **判定进站只能用 `stints.tyre_age_at_start == 0`**。
- 排除红旗：维修区停留 > 300s，或全场过半车手同圈换胎。
- 练习赛长距离过滤容差用 0.03（0.08 会产生 −1.45 秒/圈的假退化率）；取比 stint 最快圈慢 3% 以内且圈号连续的 ≥5 圈，Theil–Sen 斜率做 `degradation_rate`。
- Monaco 这类噪声大的场次长距离覆盖偏低（FP2 只有 3 位车手），是数据如实反映，不是 bug。
- OpenF1 天气 `wind_speed` 是 m/s，要 ×3.6 转 km/h。

### 网络工具
- `fetch_page` 的 404 多来自**目标站点**而非 DeepSeek 端点；已加本地兜底（维基走 `api.php` extracts，其余 httpx + lxml 抽正文）并做错误分级：`not_found` / `blocked` / `upstream_error` / `empty` / `unsupported` / `parse_error` / `invalid_url`，每种带 `hint`。不要再用 `raise_for_status()` 把状态码报在 DeepSeek 端点 URL 上。

### 部署 / 运维
- uvicorn `--reload` 子进程缺 PYTHONPATH → 脚本里显式 export。
- 免费 tunnel 域名随机变化 → 用 Cloudflare 命名 Tunnel + launchd service 常驻。
- 不要用 `/Library/LaunchDaemons` 跑后端：root 访问 `/Users/ray/Desktop` 会被 TCC/SIP 拦（`PermissionError: Operation not permitted`）。
- Pages Function 放错位置不会报错，只会让 `/api/*` 静默回退成 SPA 的 `index.html`（`200 text/html`）——看到 HTML 就先查 `functions/` 是不是在 Pages 的 Root directory 下。

## 常用命令

```bash
# 服务专用 venv（后端运行与脚本都用它）
~/.venvs/f1-strategy-assistant/bin/python

# 重启线上后端（本机即线上），然后等健康检查
launchctl kickstart -k gui/$(id -u)/f1-backend
curl http://127.0.0.1:8000/api/health

# 本地开发
./run_all.sh            # 或 ./run_backend.sh + (cd frontend && npm run dev)

# 编译检查
~/.venvs/f1-strategy-assistant/bin/python -m py_compile backend/main.py

# 前端构建验证
cd frontend && npm ci --no-audit --no-fund && npm run build

# 脚本（都需要 PYTHONPATH=$PWD）
PYTHONPATH=$PWD ~/.venvs/f1-strategy-assistant/bin/python -m backend.scripts.generate_traces --season 2026 --rounds 6 --drivers-per-race 2 --delay 3 [--include-existing]
PYTHONPATH=$PWD ~/.venvs/f1-strategy-assistant/bin/python -m backend.scripts.backfill_traces --season 2026 [--force]
PYTHONPATH=$PWD ~/.venvs/f1-strategy-assistant/bin/python -m backend.scripts.consistency_eval --trace-id <trace_id>

# 日志
tail -f ~/Library/Logs/f1-backend.log

# 公网验证（同源代理；返回 200 application/json 才说明 Function 生效）
curl -s -o /dev/null -w '%{http_code} %{content_type}\n' https://fi-strategy-assistant-website.website/api/traces

# 限流自测：连发 6 次，前 3 个放行、其余 429（用空 body 避免烧 token）
for i in $(seq 1 6); do curl -s -o /dev/null -w '%{http_code} ' -X POST -H 'Content-Type: application/json' -d '{}' https://fi-strategy-assistant-website.website/api/chat; done; echo
```

## 添加新东西的套路

- **新工具**：在 `backend/tools/<name>_tools.py` 写 async 函数 → `registry.register(...)` → 在 agents 列表里指定谁能用。
- **新 Agent**：复制 `agents/race_context.py` → 改 SYSTEM_PROMPT 和 tools → 在 `orchestrator.py:AGENT_FACTORIES` 注册 → 编排里调用。
- **新 mode**：在 `harness/router.py` 加描述 → `orchestrator.py:handle_prompt` 加分支 → 写 `_run_<mode>`。
- **前端新 SSE 事件**：在 `types/index.ts:SSEEvent` 加 member → `ChatWindow.tsx:handleEvent` 加 case → 必要时加 `MessageBubble` 渲染。
- **改 API 鉴权或路径**：同时看 `backend/main.py` 与 `functions/api/[[path]].ts`，两边要一致。

## 设计哲学

- **Iron Rule prompt + `tool_choice="required"` 双重保险**：单靠 prompt 防不住幻觉。
- **流式优先**：SSE 全程流式，前端实时呈现 thinking / text / tool / 卡片。
- **结构化输出**：Agent 间用 JSON 通信，用户面用 Markdown。
- **手写 agent 循环**：故意不用 LangChain，方便加 RL hook。
- **密钥只留在服务端**：浏览器、仓库、构建产物都不含 key。

## 最近变更

- 2026-12-11：FastF1 → OpenF1；`fetch_page` 本地兜底 + 错误分级；自洽分评估器；intake 车队别名与车手名口径修正；练习赛卡片取车手最多那节；`weather_assessment` 落到 synthesis 输出。
- 2026-12-11：客户端不再持有 `FRONTEND_API_KEY`，改由仓库根 `functions/api/[[path]].ts` 注入；后端支持逗号分隔多 key；key 已轮换，旧 key 失效。
- 2026-12-11：本 skill 从 `.kimi-code/skills/` 迁到仓库根 `skills/`，作为通用目录供不同 agent 共同维护。
- 2026-12-14：`/api/chat` 加 Cloudflare WAF 限流（10 秒 3 次/IP → 429，封 10 秒），已验证正常 200、超限 429、其它端点不受影响、到期恢复。
- 2026-12-14：新增 `greeting` mode（纯问候/能力询问/致谢/告别确定性短路，零 LLM）；router 分类 `temperature=0`；off_topic 话术改友好；pre_race 路由文案不再出现 "None 赛季"。
- 2026-12-14：`routing` 事件下线，识别结果只写后台日志，前端不再显示"识别为：xx"。
- 2026-12-14：修复 router Step 2 未归一化 `role="agent"` 导致多轮对话 422 降级 `quick_question`；`_lookup_race` 的 `query` 改为默认空串，与 schema `required: ["season"]` 对齐。已验证：真实 DeepSeek 端点带 agent 历史返回 `follow_up`；`lookup_race(season)` 只传 season 返回完整赛历；16 个工具 schema/签名审计无不一致。
- 2026-12-14：`follow_up` 在工作记忆为空时（工作记忆是进程内状态：后端重启后、或新进程里打开的旧会话）不再报「没有上下文」，改为降级到带 history 的 `quick_question`（`orchestrator.py` 的 `follow_up` 分支）；已重启线上后端验证，流正常完成且有回答。
- 2026-12-14：`_extract_season_round_from_history` 改为先扫 user 消息再扫 assistant/agent，修复 post_race 赛季继承错（分析 2026 摩纳哥后追问「那实际结果如何？」曾继承成 2021）。已验证：同一历史旧逻辑 `(2021, 8)` → 新逻辑 `(2026, None)`；重启线上后追问实际走 `_run_post_race: season=2026, round=6`，加载到 22 位车手的 2026 R6 结果。
