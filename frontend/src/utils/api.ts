import type {
  ChatRequest,
  SessionSummary,
  SessionDetail,
  MemoryListResponse,
  MemoryChangeResult,
  MemoryRecord,
  MemoryUpdatePayload,
} from "../types";

// 后端地址：默认同源 /api —— 线上由 Cloudflare Pages Function 代理并注入鉴权 key，
// 浏览器不再持有任何密钥；开发时由 vite dev server 代理（见 vite.config.ts）。
export const API_BASE = (import.meta.env.VITE_API_URL as string | undefined) ?? "/api";

// ---- Client ID（浏览器级匿名身份，用于会话隔离） ----

const CLIENT_ID_KEY = "f1_client_id";

export function getClientId(): string {
  let id = localStorage.getItem(CLIENT_ID_KEY);
  if (!id) {
    id = `client_${crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`;
    localStorage.setItem(CLIENT_ID_KEY, id);
  }
  return id;
}

export const AUTH_HEADERS: Record<string, string> = {
  "X-Client-Id": getClientId(),
};

function jsonHeaders(): Record<string, string> {
  return { "Content-Type": "application/json", ...AUTH_HEADERS };
}

// 把后端的拒绝原因原样带出来：detail 可能是字符串，也可能是带 reason 的对象
async function readError(res: Response, fallback: string): Promise<Error> {
  try {
    const data = await res.json();
    const detail = data?.detail;
    if (typeof detail === "string" && detail) return new Error(detail);
    if (detail && typeof detail === "object" && typeof detail.reason === "string") {
      return new Error(detail.reason);
    }
  } catch {
    // 响应不是 JSON，落到下面的通用信息
  }
  return new Error(`${fallback}（HTTP ${res.status}）`);
}

export async function postChat(request: ChatRequest): Promise<Response> {
  return fetch(`${API_BASE}/chat`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify(request),
  });
}

export async function checkHealth(): Promise<boolean> {
  try {
    const res = await fetch(`${API_BASE}/health`);
    return res.ok;
  } catch {
    return false;
  }
}

// ---- Sessions API ----

export async function listSessions(): Promise<SessionSummary[]> {
  const res = await fetch(`${API_BASE}/sessions`, { headers: AUTH_HEADERS });
  if (!res.ok) throw new Error(`Failed to list sessions: ${res.status}`);
  const data = await res.json();
  return data.sessions;
}

export async function getSession(sessionId: string): Promise<SessionDetail> {
  const res = await fetch(`${API_BASE}/sessions/${sessionId}`, { headers: AUTH_HEADERS });
  if (!res.ok) throw new Error(`Failed to get session: ${res.status}`);
  return res.json();
}

export async function deleteSession(sessionId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/sessions/${sessionId}`, {
    method: "DELETE",
    headers: AUTH_HEADERS,
  });
  if (!res.ok) throw await readError(res, "删除会话失败");
}

export async function updateSessionTitle(sessionId: string, title: string): Promise<void> {
  const res = await fetch(`${API_BASE}/sessions/${sessionId}`, {
    method: "PATCH",
    headers: jsonHeaders(),
    body: JSON.stringify({ title }),
  });
  if (!res.ok) throw new Error(`Failed to update title: ${res.status}`);
}

// ---- Memories API（长期记忆）----

export async function listMemories(): Promise<MemoryListResponse> {
  const res = await fetch(`${API_BASE}/memories`, { headers: AUTH_HEADERS });
  if (!res.ok) throw await readError(res, "读取长期记忆失败");
  return res.json();
}

/** 目标范围已有不同偏好（HTTP 409）：带上会被替代的记录，等用户确认或取消。 */
export class MemoryConflictError extends Error {
  conflict: MemoryRecord[];

  constructor(message: string, conflict: MemoryRecord[]) {
    super(message);
    this.name = "MemoryConflictError";
    this.conflict = conflict;
  }
}

export async function updateMemory(
  memoryId: string,
  payload: MemoryUpdatePayload,
): Promise<MemoryChangeResult> {
  const res = await fetch(`${API_BASE}/memories/${encodeURIComponent(memoryId)}`, {
    method: "PATCH",
    headers: jsonHeaders(),
    body: JSON.stringify(payload),
  });
  if (res.status === 409) {
    const data = await res.json().catch(() => null);
    const detail = data?.detail;
    if (detail && typeof detail === "object" && Array.isArray(detail.conflict)) {
      throw new MemoryConflictError(detail.reason || "目标范围已有不同的偏好", detail.conflict);
    }
  }
  if (!res.ok) throw await readError(res, "更新记忆失败");
  return res.json();
}

export async function revokeMemory(memoryId: string): Promise<MemoryChangeResult> {
  const res = await fetch(`${API_BASE}/memories/${encodeURIComponent(memoryId)}`, {
    method: "DELETE",
    headers: AUTH_HEADERS,
  });
  if (!res.ok) throw await readError(res, "撤销记忆失败");
  return res.json();
}

// ---- Feedback API ----

export async function setFeedback(
  sessionId: string,
  messageId: string,
  feedbackType: "like" | "dislike" | null,
): Promise<void> {
  const res = await fetch(`${API_BASE}/sessions/${sessionId}/feedback`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ message_id: messageId, feedback_type: feedbackType }),
  });
  if (!res.ok) throw new Error(`Failed to set feedback: ${res.status}`);
}

export async function getFeedbackStats(): Promise<{
  total_feedback: number;
  likes: number;
  dislikes: number;
  like_rate: number;
}> {
  const res = await fetch(`${API_BASE}/feedback/stats`, { headers: AUTH_HEADERS });
  if (!res.ok) throw new Error(`Failed to get feedback stats: ${res.status}`);
  return res.json();
}