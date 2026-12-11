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

## 架构

- `backend/` — FastAPI + 多 Agent 编排（Router → 数据加载 → 并行 Agent → Synthesis），SSE 流式输出
- `frontend/` — React + Vite + Tailwind，对话框 UI
- 详见 `IMPLEMENTATION_PLAN.md` 与 `FRONTEND_UPGRADE_PROGRESS.md`
