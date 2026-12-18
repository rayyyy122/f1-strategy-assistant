# F1 策略助手

面向 F1 方程式赛车的多 Agent 策略助手，对话框式交互。支持赛前策略分析、赛后复盘对比、快速问答与多轮追问。

## 本地开发

```bash
# 后端（FastAPI，localhost:8000）
./run_backend.sh

# 前端（Vite dev，localhost:5173）
cd frontend && npm run dev
```

或一键启动本地前后端：`./run_all.sh`

## 线上部署

- **前端 — Cloudflare Pages**：连接本仓库，push 到 `main` 自动构建部署
  - Build command: `cd frontend && npm install && npm run build`
  - Build output: `frontend/dist`
  - 域名: <https://fi-strategy-assistant-website.website>
  - 浏览器不持有任何密钥：前端请求同源 `/api/*`，由仓库根 `functions/api/[[path]].ts`（Pages Function）代理到后端并在服务端注入 `X-API-Key`
  - Pages 环境变量（Settings → Environment variables，Production，加密）：`FRONTEND_API_KEY`（必填，与后端 `.env` 一致）、`ORIGIN_API`（可选，默认 `https://api.fi-strategy-assistant-website.website`）
- **后端 — VPS + Cloudflare 命名 Tunnel**：FastAPI 跑在 VPS 上（systemd 服务 `f1-backend`，仅监听 `127.0.0.1:8000`），经命名隧道暴露为 <https://api.fi-strategy-assistant-website.website>
  - VPS 初始化：克隆仓库后 `sudo bash deploy/vps-setup.sh [cloudflared-token]`
  - 后端 API 变更：push 后在 VPS 上 `git pull && systemctl restart f1-backend`（手动部署，不自动）
  - 查看日志：`journalctl -u f1-backend -f`

## 回归集

28 条用例（赛前 / 赛后 / 赛道 / 快问 / 追问 / 多轮），每条固定输入、历史、数据、预期要点与禁止出现的内容：

```bash
PYTHONPATH=$PWD python -m backend.scripts.regression_run              # structural 级，零 token、零网络
PYTHONPATH=$PWD python -m backend.scripts.regression_run --json reports/regression.json
PYTHONPATH=$PWD python -m backend.scripts.regression_run --only fu_after_restart
PYTHONPATH=$PWD python -m backend.scripts.regression_run --validate    # 只校验用例文件结构
```

- `structural`（默认）：路由结果、Agent 输出、工具证据都取用例里的固定值，不打 LLM、不走网络，结果确定；只守住编排逻辑（场次继承、切站清理、记忆生命周期、证据落盘、事件序列、禁止内容），**不验证模型答案质量**。
- `full`：只固定编排器预加载的数据（赛历、比赛数据、实际结果、阵容），路由与 Agent 走真实 LLM，会消耗 token，结果随模型波动。Agent 自己调用的工具（天气、练习赛、排位、网页搜索等）仍访问真实数据源，所以 full 级不是完全确定性的。
- 用例文件：`backend/eval/cases/regression_cases.json`；运行器：`backend/eval/regression.py`。
- full 级的内容预期单独放在 `backend/eval/cases/regression_full_expectations.json`（按用例 id、按轮次一一对应）。structural 的 `key_points` / `forbidden` 断言的是「固定答案原样穿过管线」，full 跑真实模型不能照搬：模型自己算的进站窗口圈数、预测名次都不是事实，夹具里的排位与退化率也不能当事实（full 级 Agent 自调的工具读真实数据源，可能与夹具不一致）。full 级只断言三类与真实数据无关的契约：
  1. 场次与车手身份：讲对比赛与车手，不串到上一站或别的站；
  2. 可执行性：赛前分析要给出进站窗口（`pit_window_range` 只要求落在合理区间，不要求具体圈数）并点名具体配方；
  3. 不编造：缺字段澄清时不得出现进站窗口；重启后要如实说明分析结果已不在。
- full 级每轮结果里带 `answer_excerpt`（答案前 1500 字）与真实路由器的判定 `router`（模式、赛季、轮次、命中规则），失败时能直接看到模型原答案和路由走的是哪条分支，不用重跑。
- 退出码：全部通过为 0，有失败用例、用例文件问题或 full 级预期缺失为 1。
- **已修复：插入快问后的策略追问**（提交 `7d8dae0`）。此前 `mt_quick_between_analysis` 第 3 轮稳定失败：赛前分析后插入一轮快问，再追问「为什么选硬胎」时，路由器把它判成 `quick_question`，走单 Agent 快问路径、没有 `strategy_card`。现在路由器在有分析上下文（工作记忆里还留着分析结果，或已确认场次）时，用确定性规则把这类解释性/假设性追问判成 `follow_up`，零模型调用；纯知识问答（「什么是硬胎」「DRS 规则」）仍走快问。`reports/baseline_full_20261218.json`（27/28）生成于修复前，仍保留那条 FAIL；修复后的证据是局部复测报告 `reports/baseline_full_retest_20261218.json`。

### 基线报告

```bash
PYTHONPATH=$PWD python -m backend.scripts.baseline
PYTHONPATH=$PWD python -m backend.scripts.baseline --out reports/baseline_20261216.json
```

报告记录代码版本（git commit 与未提交改动清单）、模型、数据快照（轨迹与会话清单、用例与夹具文件 sha256）、回归集逐项结果、要点通过率、本地轨迹自洽分、证据覆盖率、R9 三态分布、预测准确率、本次运行的 token 用量，以及失败样本（回归失败项、低分或 R9 有发现的轨迹）。structural 级不需要 API key 和网络。
注意：structural 级的要点通过率只说明固定答案能穿过管线，不代表模型的关键事实正确率；模型答案质量的基线要用 `--level full` 另行生成。

full 级逐条在独立子进程里跑（默认单条 900 秒硬超时），结果写进缓存文件，中断后重跑只补没跑完的用例。缓存键覆盖相关代码、提示词、模型配置、数据夹具、记忆开关（环境变量 `F1_MEMORY_*` 或 `--switch K=V`）、用例文件与 full 级预期文件——任何一项变化，旧缓存自动失效；开关不同的两组结果各自成组、互不命中。报告分列缓存命中数、实际执行数与本次新增 token。

复测与局部运行：

```bash
PYTHONPATH=$PWD python -m backend.scripts.baseline --print-cache-key                # 只看缓存键与指纹组成
PYTHONPATH=$PWD python -m backend.scripts.baseline --level full --no-cache \
  --only mt_quick_between_analysis,fu_safety_car_lap15,qq_drs_definition \
  --out reports/baseline_full_retest.json                                            # 局部复测：不读也不写缓存
PYTHONPATH=$PWD python -m backend.scripts.baseline --level full --force qq_thanks    # 按用例强制重跑，其余命中缓存
```

局部复测的报告会标注 `scope.partial` 与实际运行的用例清单，通过率只代表跑过的那几条，不要据此推算全量。跑 full 级前建议用 `caffeinate -dimsu` 兜住休眠：进程被休眠冻结时单条超时不会生效。

## 架构

- `backend/` — FastAPI + 多 Agent 编排（Router → 数据加载 → 并行 Agent → Synthesis），SSE 流式输出
- `frontend/` — React + Vite + Tailwind，对话框 UI
- 详见 `IMPLEMENTATION_PLAN.md` 与 `FRONTEND_UPGRADE_PROGRESS.md`
