"""FastAPI 入口 + SSE 路由。"""

import asyncio
import json
from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .harness.orchestrator import handle_prompt
from .harness.logger import get_logger
from .memory.manager import MemoryManager
from .memory import session_store
from .config import FRONTEND_API_KEY, long_term_memory_enabled

logger = get_logger(__name__)

app = FastAPI(title="F1 策略助手")

# CORS：仅允许 Pages 正式/预览域名与本地开发
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://fi-strategy-assistant-website.website",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_origin_regex=r"https://.*\.pages\.dev",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---- 鉴权 ----

def _valid_api_keys() -> set[str]:
    """支持逗号分隔的多个 key，便于零停机轮换（新旧 key 同时有效一段时间）。"""
    return {k.strip() for k in (FRONTEND_API_KEY or "").split(",") if k.strip()}


async def require_api_key(x_api_key: str | None = Header(default=None)):
    """校验 X-API-Key header。未配置则跳过；配置多个（逗号分隔）时任一命中即通过。

    生产环境下这个 header 由 Cloudflare Pages Function 在服务端注入，
    浏览器不持有 key（见 frontend/functions/api/[[path]].ts）。
    """
    keys = _valid_api_keys()
    if not keys:
        return
    if not x_api_key or x_api_key not in keys:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


async def get_client_id(x_client_id: str | None = Header(default=None)) -> str | None:
    """提取 X-Client-Id header，用于会话归属隔离。允许为空（向后兼容）。"""
    return x_client_id



# 进行中的 MemoryManager 缓存（运行时内存状态，与磁盘 session_store 分开）
memory_cache: dict[str, MemoryManager] = {}


def get_or_create_memory(session_id: str) -> MemoryManager:
    if session_id not in memory_cache:
        m = MemoryManager()
        m.new_session(session_id)
        memory_cache[session_id] = m
    return memory_cache[session_id]


# ---- 请求模型 ----

class ChatRequest(BaseModel):
    prompt: str
    session_id: str | None = None
    history: list[dict] = []


class CreateSessionRequest(BaseModel):
    title: str | None = None


class UpdateTitleRequest(BaseModel):
    title: str


class FeedbackRequest(BaseModel):
    message_id: str
    feedback_type: str  # "like" | "dislike" | None


class UpdateMemoryRequest(BaseModel):
    value: str | None = None
    scope: dict | None = None
    expires_at: str | None = None
    utterance: str | None = None
    confirm_supersede: list[str] | None = None  # 用户确认可以被替代的记录 id（M1-4k）


# ---- 端点 ----

@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/sessions")
async def list_sessions(
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """列出当前用户的会话（按更新时间倒序）。"""
    return {"sessions": session_store.list_sessions(owner_id=client_id)}


@app.get("/api/sessions/{session_id}")
async def get_session(
    session_id: str,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """获取会话完整消息历史。仅会话所有者可访问。"""
    session = session_store.get_session(session_id, owner_id=client_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


@app.post("/api/sessions")
async def create_session(
    request: CreateSessionRequest,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """显式创建新会话（可选，POST /api/chat 也会自动创建）。"""
    session = session_store.create_session(
        title=request.title or "新对话",
        owner_id=client_id,
    )
    return session


@app.delete("/api/sessions/{session_id}")
async def delete_session(
    session_id: str,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """删除会话。仅会话所有者可删除；来源为该会话的长期记忆一并清理。

    先清理长期记忆再删会话（M1-4c）：清理失败且没能排队时保留会话并返回 503，
    用户重试即可，不会出现「会话已删、记忆没清」的状态。开关关闭时也履行清理。
    """
    from .memory import long_term_store as memory_store
    from .memory import user_control

    if session_store.get_session(session_id, owner_id=client_id) is None:
        raise HTTPException(status_code=404, detail="Session not found")

    cleanup = user_control.cleanup_session(client_id, session_id)
    if cleanup.outcome == memory_store.CLEANUP_FAILED:
        raise HTTPException(
            status_code=503,
            detail={"reason": cleanup.reason, "memory_cleanup": memory_store.CLEANUP_FAILED,
                    "deleted": False},
        )
    if not session_store.delete_session(session_id, owner_id=client_id):
        raise HTTPException(status_code=404, detail="Session not found")
    memory_cache.pop(session_id, None)
    return {"deleted": True, "id": session_id, "memories_cleaned": len(cleanup.affected),
            "memory_cleanup": cleanup.outcome}


@app.get("/api/memories")
async def list_memories(
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """查看当前用户的长期记忆（含待核、已替代、已撤销），供用户管理。

    enabled：长期记忆开关；cleanup：删除会话时排队中的清理任务状态（M1-4c）。
    """
    from .memory import user_control

    enabled = long_term_memory_enabled()
    return {
        "enabled": enabled,
        "memories": user_control.list_for_user(client_id),
        "cleanup": (user_control.cleanup_status(client_id) if enabled
                    else {"status": "done", "pending_sessions": []}),
    }


@app.patch("/api/memories/{memory_id}")
async def update_memory(
    memory_id: str,
    request: UpdateMemoryRequest,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """更新一条记忆。value、scope、expires_at 至少给出一项，没给的表示不改。

    显式传 null：scope 表示清空适用范围，expires_at 表示清除有效期；value 不能为 null。
    """
    from .memory import user_control

    fields = request.model_fields_set
    if not fields & {"value", "scope", "expires_at"}:
        raise HTTPException(status_code=400, detail="至少给出 value、scope 或 expires_at 之一")
    if "value" in fields and request.value is None:
        raise HTTPException(status_code=400, detail="value 不能为空；不改值时请不要提交该字段")
    scope = request.scope if "scope" in fields else None
    if "scope" in fields and scope is None:
        scope = {}
    expires_at = request.expires_at if "expires_at" in fields else None
    if "expires_at" in fields and not (expires_at or "").strip():
        expires_at = ""

    result = await user_control.update(
        client_id, memory_id, request.value,
        scope=scope, expires_at=expires_at,
        utterance=request.utterance,
        confirm_supersede=request.confirm_supersede,
    )
    if result.outcome == user_control.OUTCOME_CONFLICT:
        # 目标范围已有不同偏好：返回 409 与会被替代的记录，等用户明确确认（M1-4k）
        raise HTTPException(status_code=409, detail={
            "reason": result.reason, "outcome": result.outcome,
            "memory_id": result.memory_id, "conflict": result.conflict or [],
        })
    if not result.ok:
        raise HTTPException(status_code=404 if result.not_found else 400, detail=result.reason)
    return result.to_dict()


@app.delete("/api/memories/{memory_id}")
async def revoke_memory(
    memory_id: str,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """撤销一条记忆：之后不再注入。"""
    from .memory import user_control

    result = user_control.revoke(client_id, memory_id)
    if not result.ok:
        raise HTTPException(status_code=404 if result.not_found else 400, detail=result.reason)
    return result.to_dict()


@app.patch("/api/sessions/{session_id}")
async def update_session_title(
    session_id: str,
    request: UpdateTitleRequest,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """更新会话标题。仅会话所有者可修改。"""
    if session_store.update_title(session_id, request.title, owner_id=client_id):
        return {"updated": True, "id": session_id, "title": request.title}
    raise HTTPException(status_code=404, detail="Session not found")


@app.post("/api/sessions/{session_id}/feedback")
async def set_message_feedback(
    session_id: str,
    request: FeedbackRequest,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """设置消息的用户反馈（点赞/点踩）。仅会话所有者可操作。"""
    if request.feedback_type not in ("like", "dislike", None):
        raise HTTPException(status_code=400, detail="Invalid feedback_type")

    feedback_type = request.feedback_type if request.feedback_type else None
    if session_store.set_feedback(session_id, request.message_id, feedback_type, owner_id=client_id):
        return {"success": True, "feedback_type": feedback_type}
    raise HTTPException(status_code=404, detail="Session or message not found")


@app.get("/api/feedback/stats")
async def get_feedback_stats(_: None = Depends(require_api_key)):
    """获取反馈统计（用于 RLHF）。"""
    return session_store.get_feedback_stats()


@app.get("/api/traces")
async def list_traces(
    season: int | None = None,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """列出当前用户自己的预测轨迹和准确率统计（按归属隔离）。"""
    from .memory.trace_store import compute_accuracy, list_traces_for_owner

    if not (client_id or "").strip():
        # 归属不明：不返回任何人的轨迹
        return {"traces": [], "accuracy": {"total": 0}}
    return {
        "traces": list_traces_for_owner(client_id, season),
        "accuracy": compute_accuracy(season, owner_id=client_id),
    }


@app.post("/api/chat")
async def chat(
    request: ChatRequest,
    _: None = Depends(require_api_key),
    client_id: str | None = Depends(get_client_id),
):
    """核心端点：接收用户 prompt，SSE 流式返回 Agent 分析结果。"""
    # 自动创建或获取会话（校验归属）
    if request.session_id and session_store.get_session(request.session_id, owner_id=client_id):
        session_id = request.session_id
        is_new_session = False
    else:
        new_session = session_store.create_session(
            title=session_store.generate_title_from_prompt(request.prompt),
            owner_id=client_id,
        )
        session_id = new_session["id"]
        is_new_session = True

    memory = get_or_create_memory(session_id)

    logger.info(f"POST /api/chat session={session_id} new={is_new_session} client={client_id} prompt={request.prompt[:80]}...")

    # 立即持久化用户消息
    session_store.append_message(session_id, role="user", content=request.prompt, owner_id=client_id)

    # 收集 assistant 输出，用于持久化
    assistant_text_parts: list[str] = []
    final_strategy: dict | None = None
    final_comparison: dict | None = None
    data_cards: list[dict] = []

    async def event_stream():
        nonlocal final_strategy, final_comparison

        # 首先发送 session_meta，让前端获得 session_id
        meta = {
            "type": "session_meta",
            "session_id": session_id,
            "is_new": is_new_session,
        }
        yield _format_sse(meta)

        try:
            async for event in handle_prompt(
                prompt=request.prompt,
                history=request.history,
                memory=memory,
                owner_id=client_id,
                session_id=session_id,
            ):
                # 记录关键事件
                etype = event.get("type")
                if etype == "agent_text":
                    assistant_text_parts.append(event.get("delta", ""))
                elif etype == "strategy_card":
                    final_strategy = event.get("strategy")
                elif etype == "comparison_card":
                    final_comparison = event.get("comparison")
                elif etype == "data_card":
                    data_cards.append({
                        "card_type": event.get("card_type"),
                        "data": event.get("data"),
                    })

                yield _format_sse(event)

        except Exception as e:
            logger.error(f"Error: {e}")
            yield _format_sse({"type": "error", "message": str(e)})

        finally:
            # 持久化 assistant 消息
            assistant_content = "".join(assistant_text_parts)
            extra: dict = {}
            if data_cards:
                extra["data_cards"] = data_cards
            if final_strategy:
                extra["strategy"] = final_strategy
            if final_comparison:
                extra["comparison"] = final_comparison

            # 日志记录用户实际看到的完整回复内容
            logger.info(
                f"=== USER-FACING RESPONSE (session={session_id}) ===\n"
                f"PROMPT: {request.prompt}\n"
                f"--- ASSISTANT TEXT ({len(assistant_content)} chars) ---\n"
                f"{assistant_content}\n"
                f"--- EXTRAS ---\n"
                f"data_cards: {len(data_cards)}, strategy: {bool(final_strategy)}, comparison: {bool(final_comparison)}\n"
                f"=== END RESPONSE ==="
            )

            try:
                session_store.append_message(
                    session_id,
                    role="assistant",
                    content=assistant_content,
                    extra=extra or None,
                    owner_id=client_id,
                )
            except Exception as e:
                logger.error(f"持久化失败: {e}")

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _format_sse(event: dict) -> str:
    """格式化为 SSE 消息。"""
    data = json.dumps(event, ensure_ascii=False, default=str)
    return f"event: {event.get('type', 'message')}\ndata: {data}\n\n"


# ---- 启动入口 ----

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=True)