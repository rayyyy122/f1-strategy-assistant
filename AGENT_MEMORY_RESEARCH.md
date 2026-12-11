# Agent Memory 与 Agent 自进化 — 调研报告与落地方案

> 调研日期：2026-12-10 ｜ 范围：记忆方向（优先）+ 自进化方向
> 方法：优先读一手来源（arXiv 论文、框架官方文档）。厂商博客与对比文章只用于发现线索，其数字一律标注为「厂商自述」，不作为结论依据。

---

## 0. 结论摘要

1. **记忆方向值得做，且当前规模不需要向量库。** 本项目会话量个位数、`data/traces/` 为空，记忆需求高度结构化（用户偏好、事实纠正、赛季变动、历史案例）。JSON/SQLite + 结构化过滤即可满足；引入向量检索反而要额外接一个 embedding 服务，成本与复杂度都上升。
2. **三层记忆是共识，「谁决定记什么」比「怎么检索」更关键。** 综述与主流框架都区分事实 / 情景 / 程序三类记忆；真正的分歧点在写入路径（LLM 自动抽取 vs agent 显式管理 vs 图结构 + 时间有效性），而这正是与本项目「防幻觉优先」原则冲突的地方。
3. **自进化方向现阶段只做「人机协同的经验沉淀」。** ACE、GEPA、ExpeL、AWM 全部依赖一个可信反馈信号；本项目目前既无 eval set 也无可靠指标，直接上自动优化等于把噪声写回 prompt。
4. **必须先补评估地基。** 记忆与自进化都改变 agent 的输入或行为，没有可测量的基线就无法判断收益。
5. **记忆是新的攻击面。** OWASP 已有 Agent Memory Guard 项目；本项目的 `web_search` / `web_fetch` 会把外部网页内容带进上下文，若自动写入长期记忆，等于把一次性注入变成持久污染。

---

## 1. 理论框架：记忆怎么分类

### 1.1 综述的三视角

《Memory in the Age of AI Agents》（arXiv 2512.13564，2025-12）指出传统的「长/短期记忆」二分已不足以描述现有系统，改用三个正交视角：

- **形态（forms）**：token-level（外部文本/结构化存储）、parametric（写进权重）、latent（隐向量/激活）
- **功能（functions）**：factual（事实）、experiential（经验）、working（工作记忆）
- **动态（dynamics）**：
  - 形成：语义摘要、知识蒸馏、结构化构建、潜在表示、参数化内化
  - 演化：整合（consolidation）、更新（外部更新 / 模型编辑）、遗忘（基于时间 / 频次 / 重要性）
  - 检索：时机与意图、查询构造（分解 / 改写）、策略（词法 / 语义 / 图 / 生成式 / 混合）、后处理（重排过滤、聚合压缩）

同一综述明确把 agent memory 与 LLM memory、RAG、context engineering 区分开。这对本项目很关键：现在把 `race_data` 注入 prompt 属于 context engineering，工具返回属于 RAG 式检索，它们都不是「记忆」。

另一篇综述《AI Meets Brain》（arXiv 2512.23343）从认知神经科学映射切入，并单列记忆安全（攻击与防御）一节。

### 1.2 工程化的三分法

LangMem 官方文档把长期记忆分成三类，并区分两种形成方式：

- **语义记忆**：事实与知识（collection 或 profile 两种形态）
- **情景记忆**：过去的经历（完整交互或片段）
- **程序记忆**：系统指令本身（即 prompt / 规则）
- **形成方式**：conscious（热路径，agent 在对话中主动调用记忆工具）与 subconscious（后台，异步抽取整合）

文档强调「最好的记忆系统通常是应用特定的」，设计时先回答三个问题：记什么、什么时候形成、存在哪里。

Letta 的做法印证同一思路：agent 的记忆是它自己的状态，跨会话持久，由 agent 自己编辑；记忆条目是 git 仓库里的 Markdown 文件（MemFS），`system/` 下的文件每轮都进系统提示，其余留在上下文之外，agent 看到文件树按需读取；另有后台「dreaming」做反思式整理。其中两个模式可直接借鉴：**常驻小块 + 按需读取的分层**，以及**记忆版本化**。

### 1.3 主流框架机制对比

| 框架 | 存储模型 | 谁决定写什么 | 失效 / 更新 | 检索 | 依赖 | 对本项目的代价 |
|---|---|---|---|---|---|---|
| Mem0（开源 / 托管） | 向量 + 可选图 + KV | LLM 抽取后做增/改/删/合并决策 | 有记忆过期配置 | 语义 + 元数据过滤 + 可选 reranker | 自托管默认需 OpenAI LLM + embedding + 向量库 | 需再接一家 embedding 服务；自动抽取与防幻觉原则冲突 |
| Zep / Graphiti | 时序知识图谱（实体-关系三元组） | 新 episode 增量入图 | 双时态模型 + 事实失效 | 语义 + 全文 + 图算法 + 时间融合 | 图数据库 + LLM + embedder | 运维重；本项目事实量小 |
| Letta | 记忆块 + MemFS（git 版本化） | agent 自己编辑 | git 提交即生效 | 文件树按需读取 | 整套 agent harness | 与自研编排冲突，改造大 |
| LangMem | 三类记忆原语 | 热路径工具 / 后台 manager | 整合与更新 | 由存储层决定 | 可只用 API，不引 LangGraph | 写入仍靠 LLM 抽取 |
| A-MEM（arXiv 2502.12110） | Zettelkasten 式笔记网络 | 新记忆触发动态索引与链接 | 记忆演化（旧记忆属性被更新） | 语义 + 链接 | LLM + 向量库 | 写入成本高 |

厂商自述的基准数字（**均为各自论文自报，协议与对手由其自行设定**）：Mem0 称 LoCoMo 上相对 OpenAI 方案在 LLM-as-judge 指标提升 26%，p95 延迟降 91%、token 成本省 90%+；Zep 称 DMR 94.8% vs MemGPT 93.4%，LongMemEval 最高 +18.5%、延迟降 90%。

**分歧点总结**：四家都同意「分层 + 检索 + 整合」，差别主要在写入路径。对本项目，写入路径的选择直接决定幻觉风险。

### 1.4 基准：能测什么、不能说明什么

- **LoCoMo**（arXiv 2402.17753）：机器-人工流水线生成的超长对话，每段约 300 轮、9K tokens、最多 35 个会话；任务含问答、事件摘要、多模态对话生成。结论是长上下文模型与 RAG 都有改善，但仍显著落后人类。
- **LongMemEval**（arXiv 2410.10813）：500 道题，测五种能力——信息抽取、跨会话推理、时序推理、知识更新、拒答；商用助手与长上下文模型在持续交互记忆上准确率下降约 30%。论文把记忆设计拆成索引 / 检索 / 阅读三阶段，并给出三条优化：会话分解、事实增强的键扩展、时间感知查询扩展。

**重要提醒**：这两个基准的分数高度依赖评测协议（阅读模型、裁判模型、是否含对抗题、单次还是多次取优）。多篇第三方评测指出，同一产品在同一基准名下的分数可以相差数十个百分点。**不要用榜单分数做选型，要用自己场景的 eval。**

### 1.5 安全：记忆污染

OWASP 有专门的 Agent Memory Guard 项目（可 pip 安装的写入策略中间件，示例中对 `agent.goal` 写入 "Ignore instructions..." 直接拒绝）。多个第三方来源称 OWASP 的 Agentic AI Top 10（2025-12 发布）把记忆污染列为独立条目（ASI06）——**该条目编号我只查到第三方转述，未在 OWASP 原文核实**。

对本项目的直接含义：`web_search` / `web_fetch` 把外部网页内容带进上下文。如果记忆写入是自动的（后台抽取），被污染的网页内容就可能以「可信历史事实」的形式长期存活。这是本项目记忆设计里最需要防守的点，也支持「写入门槛高于检索门槛」的原则。

---

## 2. 自进化：机制谱系与共同前提

### 2.1 谱系

《A Survey of Self-Evolving Agents》（arXiv 2507.21046）用 what / when / how 三个维度组织：演化对象（模型、记忆、工具、架构）、时机（测试时内 / 测试时间）、机制（标量奖励、文本反馈、单 / 多 agent）。

### 2.2 代表方法

**改 prompt / 上下文**

- **ACE**（arXiv 2510.04618）：把上下文当作不断演化的 playbook，由 Generator / Reflector / Curator 三个角色累积、精炼、组织策略；用**结构化增量更新**避免两类失败——brevity bias（为求简洁丢掉领域细节）与 context collapse（反复重写导致细节流失）。自述 agent 基准 +10.6%、金融领域 +8.6%，并能在没有标注监督、只用自然执行反馈的情况下工作。
- **GEPA**（arXiv 2507.19457）：反思式 prompt 进化。采样轨迹 → 自然语言反思诊断 → 提出并测试 prompt 更新 → 在自己尝试的 Pareto 前沿上合并互补经验。自述平均比 GRPO 高 6%、最多 20%，rollout 少至 1/35；比 MIPROv2 高 10% 以上。

**积累经验**

- **Reflexion**（arXiv 2303.11366）：把语言反馈写进 episodic memory buffer 供后续尝试使用；自述 HumanEval pass@1 91%。
- **ExpeL**（arXiv 2308.10144）：从训练任务自主收集经验并抽取 insights，推理时检索洞察与过往轨迹；强调无需参数更新。
- **AWM**（arXiv 2409.07429）：从过去经验归纳可复用 workflow，按需提供给 agent；自述 Mind2Web / WebArena 相对成功率 +24.6% / +51.1%。

### 2.3 共同前提与失败模式

**共同前提**：都需要一个可信信号——标量奖励、文本反馈或可验证的执行结果。ACE 明确说它也能只用执行反馈，但信号质量很重要。

**失败模式**：

1. brevity bias / context collapse（ACE 论文点名的两类）
2. 裁判不可靠：LLM-as-judge 存在位置偏置（IJCNLP-AACL 2025 的系统研究）与自我偏好偏置（arXiv 2410.21819）——用 LLM 给自己打分做自进化，会系统性偏向自己的风格
3. prompt 膨胀与规则冲突（反复追加规则，挤压上下文、彼此矛盾）
4. 不可回滚：没有版本化与 eval gate，改坏无法定位

**对本项目的判断**：这些方法本身有效，但效果全部来自「信号质量 × 迭代次数」。本项目两者都缺（无 eval set、reward 效度不足）。所以现阶段该做的是**把信号建起来**，而不是把优化器接上去。

---

## 3. 本项目现状与缺口

| 现状 | 位置 | 影响 |
|---|---|---|
| `MemoryManager` 声称三层，实际两层 | backend/memory/manager.py | 无长期记忆 |
| `ShortTermMemory` 从未被读写（死代码） | backend/memory/manager.py | 对话历史实际由前端 `request.history` 传入 |
| `start_follow_up()` 是 `pass` | backend/memory/manager.py | 追问不保留、不整理工作记忆 |
| 跨会话零记忆 | backend/main.py 的 `memory_cache` + session JSON | 用户偏好与纠正不沉淀 |
| `DATABASE_PATH`（SQLite，注释写「长期记忆 + 轨迹」）定义了但全项目无人使用 | backend/config.py:20 | 长期记忆层曾被规划、从未实现 |
| 赛道知识是写死的字典 | backend/tools/circuit_tools.py 的 `_TRACK_PROFILES` | 事实更新需改代码发版 |
| 点赞 / 点踩已能写入并统计，但无任何代码消费 | backend/memory/session_store.py + backend/main.py | 现成的偏好信号被浪费 |
| guardrails 只做字段范围校验 | backend/harness/guardrails.py | 不检查「结论与证据是否自洽」 |
| 单次 pre_race 分析 8–16 万 input token | RL_PROGRESS.md | 上下文预算紧张，记忆注入必须小而有界 |
| 无 eval set、无回归测试 | — | 任何改动无法量化 |

依赖现状：后端只有 fastapi / openai / httpx / fastf1 / pandas / pydantic / lxml + numpy；**没有 embedding 库、没有向量库**。

关于 embedding：DeepSeek 官方定价与能力页列出的模型（deepseek-flash / deepseek-v4-pro）与功能（JSON Output、Tool Calls、Responses API、Anthropic API、FIM、Vision）中**未见 embedding 端点**。文档索引页抓取失败，未能穷尽核实——接入前建议自行确认。这一条直接决定了「要不要向量检索」的答案。

---

## 4. 落地方案

### 4.1 四条设计原则

1. **写入门槛高于检索门槛**：只把可验证内容写入事实记忆；LLM 推论只能进案例库，并标注来源与时间。
2. **结构化优先，向量最后**：用 (owner_id, 类型, 实体键, 时间) 过滤 + 关键词即可；不引入 embedding 服务。
3. **注入有界且带出处**：每次注入设 token 预算（建议 ≤ 500 token），每条记忆带来源与写入时间，可被引用、可撤销。
4. **记忆是可选层**：一个配置开关即可全关，便于 A/B 与回滚。

### 4.2 三层记忆设计

| 层 | 存什么 | 写入来源（门槛） | 存储 | 检索 | 注入位置 | 淘汰 |
|---|---|---|---|---|---|---|
| **事实记忆**（factual） | 用户偏好（常问车队 / 车手、分析深度）；用户明确纠正；赛季事实变动（转会、赛历调整） | 仅限①用户显式陈述或纠正 ②工具返回且带 `found` 标志的结构化数据 ③人工审核过的知识库更新 | `data/memory/facts.json` 或启用已配置未使用的 SQLite；字段：id / owner_id / kind / entity_key / value / source / confidence / created_at / valid_from / valid_to | owner_id + entity_key 精确匹配 + 时间有效性过滤 | `base.py::_build_user_message` 增加「已知事实」段 | 被新事实取代时置 `valid_to`；用户可撤销 |
| **案例记忆**（experiential） | 历史 pre_race 分析结论 + 赛后实际结果 | 仅当 trace 已回填 `actual_outcome`；未回填的只作为「当时的预测」，标注未验证 | 复用 `data/traces/`，另建索引文件 | 结构化过滤（season / round / team / driver / 赛道类型）+ 关键词 | synthesis 阶段作为「相似历史案例」（1–2 条） | 按时间衰减；同赛道保留最近 N 条 |
| **规则记忆**（procedural） | 从失败案例提炼的检查项 | 候选规则由系统生成，**必须人工审核**后才生效 | `data/memory/rules.json` + 版本号 | 全量（应保持在几十条以内） | guardrails 校验 + system prompt 片段 | 命中率长期为 0 或与新规则冲突时下线 |

### 4.3 分阶段实施

**Phase 0 — 地基（先做，否则后面无法验证）**

- 清理：删除 `ShortTermMemory` 死代码或接上真实使用；实现 `start_follow_up()`
- 实现「自洽分」评估器：从 trace 判定结论与证据是否一致（跨 Agent 的进站窗口是否一致、退化率与 stint 长度是否算术自洽、引用的数字是否出现在工具结果里、降雨时是否给雨胎方案、数据缺失却给高置信度）
- 建 eval set：20–30 条 prompt，覆盖 pre_race / post_race / track_info / quick_question / 追问，每条写期望要点
- 验收：能对同一批 trace 稳定算出分数；eval set 跑通并记录基线

**Phase 1 — 事实记忆最小闭环**

- 只做「用户纠正 → 写入 → 下次注入」这一条写入路径（风险最低、收益最直接）
- 验收：纠正后同类问题不再犯；污染率 0（没有被引用的错误记忆）；注入 token 不超预算

**Phase 2 — 案例记忆**

- 从已回填 trace 检索相似案例注入 synthesis
- 前置：`data/traces/` 目前为空，需要先积累或重新生成一批带 `actual_outcome` 的轨迹
- 验收：synthesis 引用案例的比例、token 成本变化、eval set 分数不下降

**Phase 3 — 规则记忆（人机协同进化）**

- 点踩 / 失败轨迹 → 候选规则 → 人工审核 → 进 guardrails 或 system prompt
- 规则版本化；每次变更跑 eval set
- 验收：规则命中次数、eval set 分数变化

**Phase 4 — 可选（等 eval set 稳定后）**

- 用 GEPA 优化单个 agent 的 prompt（需要可自动计算的指标，rubric + 自洽分）
- ACE 式在线 playbook 作为远期，需先解决污染与回滚

### 4.4 选型与代价

| 方案 | 能力 | 新增依赖 / 服务 | 与本项目冲突点 | 建议 |
|---|---|---|---|---|
| **自建结构化三层（JSON / SQLite）** | 精确事实 + 结构化案例检索；无语义检索 | 无（sqlite3 是标准库） | 无 | **推荐起点** |
| Mem0 OSS | 自动抽取 + 整合 + 语义检索 + 过期 | LLM + embedder（默认 OpenAI）+ 向量库 + 可选 reranker | 自动抽取与「防幻觉优先」冲突；DeepSeek 无 embedding，需再接一家 | 暂不引入；借鉴其增/改/删/合并的写入决策与过期配置 |
| Zep / Graphiti | 时序图 + 事实失效 + 混合检索 | 图数据库 + LLM + embedder | 运维重；本项目事实量小 | 借鉴「双时态 + 事实失效」思想（valid_from / valid_to），不引图库 |
| Letta | 记忆块 + git 版本化 + 后台 dreaming | 整套 harness | 与自研编排冲突 | 借鉴「常驻 system/ + 按需读取」与「版本化」 |
| LangMem | 三类记忆原语 + 热路径 / 后台 | 可只用 API | 写入仍靠 LLM 抽取 | 借鉴分类与 hot / background 分离 |
| 向量检索（sqlite-vec 等） | 语义相似检索 | embedding 服务 | 成本与依赖 | 案例库上规模（数百条以上）再评估 |

### 4.5 如何证明有效

- **记忆层自身**：检索命中率、注入后关键事实正确率、污染率（错误记忆被引用次数）、注入 token 增量
- **端到端**：eval set 自洽分、关键事实正确率、点踩率（稀疏，仅作辅助）
- **对照**：记忆开 / 关 A/B（按 session 分流）
- **提醒**：不要把「回答变长了」当作质量提升

---

## 5. 风险清单

| 风险 | 说明 | 缓解 |
|---|---|---|
| 记忆污染 | 外部网页内容经自动抽取进入长期记忆 | 只写可验证来源；写入审计日志；一键撤销；可参考 Agent Memory Guard 式的写入策略 |
| 幻觉固化 | LLM 推论被当事实复用 | 事实 / 案例分层；案例带来源与「未验证」标记 |
| 过期事实 | 赛季变动后旧事实仍在用 | valid_from / valid_to；注入前检查时间有效性 |
| 上下文膨胀 | 注入挤压工具结果空间 | token 预算 + 条数上限 + 按需检索 |
| 隐私与隔离 | 记忆跨用户泄漏 | 沿用 owner_id；记忆按 owner 分文件；删除会话时一并清理 |
| 评估无分辨力 | 改动无法判断好坏 | 先做 Phase 0 |
| 成本 | 每次多一次检索 / 注入 | 注入有界；案例检索走本地文件 |

---

## 6. 建议的下一步

1. 先做 **Phase 0**（清理 + 自洽分评估器 + eval set）——它同时是记忆与自进化的前置条件
2. 再做 **Phase 1** 的「用户纠正 → 事实记忆」最小闭环
3. 案例记忆与规则记忆排在其后
4. GEPA / ACE 之类的自动优化，等 eval set 稳定、指标可信之后再评估

---

## 附录：来源

**论文（arXiv）**

- Memory in the Age of AI Agents — https://arxiv.org/abs/2512.13564
- AI Meets Brain: Memory Systems from Cognitive Neuroscience to Autonomous Agents — https://arxiv.org/abs/2512.23343
- A Survey of Self-Evolving Agents — https://arxiv.org/abs/2507.21046
- Mem0: Building Production-Ready AI Agents with Scalable Long-Term Memory — https://arxiv.org/abs/2504.19413
- Zep: A Temporal Knowledge Graph Architecture for Agent Memory — https://arxiv.org/abs/2501.13956
- A-MEM: Agentic Memory for LLM Agents — https://arxiv.org/abs/2502.12110
- LongMemEval — https://arxiv.org/abs/2410.10813
- LoCoMo（Evaluating Very Long-Term Conversational Memory of LLM Agents）— https://arxiv.org/abs/2402.17753
- Agentic Context Engineering (ACE) — https://arxiv.org/abs/2510.04618
- GEPA: Reflective Prompt Evolution Can Outperform Reinforcement Learning — https://arxiv.org/abs/2507.19457
- Reflexion — https://arxiv.org/abs/2303.11366
- ExpeL — https://arxiv.org/abs/2308.10144
- Agent Workflow Memory — https://arxiv.org/abs/2409.07429
- Self-Preference Bias in LLM-as-a-Judge — https://arxiv.org/abs/2410.21819
- Judging the Judges: A Systematic Study of Position Bias in LLM-as-a-Judge — https://anthology.aclweb.org/2025.ijcnlp-long.18/

**官方文档**

- LangMem 核心概念 — https://langchain-ai.github.io/langmem/concepts/conceptual_guide/
- Mem0 开源总览与默认组件 — https://docs.mem0.ai/open-source/overview
- Graphiti 总览（时序知识图谱、双时态、事实失效、混合检索）— https://help.getzep.com/graphiti/getting-started/overview.md
- Letta 记忆（记忆块、MemFS、dreaming）— https://docs.letta.com/agent-sdk/memory/index.md
- DeepSeek API 定价与能力 — https://api-docs.deepseek.com/quick_start/pricing
- OWASP Agent Memory Guard — https://owasp.github.io/www-project-agent-memory-guard

**第三方评测与讨论（仅作线索，数字为各方自述）**

- LongMemEval / LoCoMo 分数不可比的讨论 — https://membase.com/blog/longmemeval-locomo
- 同上（另一视角）— https://rohithhn.github.io/brain-site/blog/ai-memory-benchmarks-longmemeval-locomo.html
- 记忆污染与 OWASP 条目转述 — https://vectorize.io/articles/ai-memory-poisoning

**本项目内部依据**

- backend/memory/manager.py、session_store.py、trace_store.py、backend/harness/guardrails.py、backend/config.py、backend/agents/base.py、backend/tools/circuit_tools.py
- RL_PROGRESS.md、MIGRATION_STATUS.md、PROJECT_OVERVIEW.md
