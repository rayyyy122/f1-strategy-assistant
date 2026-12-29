export interface ChatRequest {
  prompt: string;
  session_id?: string;
  history: { role: string; content: string }[];
}

export interface StrategyData {
  recommended_strategy: string;
  pit_window: string;
  predicted_position: string;
  predicted_total_time?: string;
  key_assumptions: string[];
  risk_factors: { risk: string; probability: string; impact: string }[];
  alternatives: string[];
  confidence: number;
  reasoning: string;
}

export interface TrackCardData {
  name: string;
  locality: string;
  country: string;
}

export interface WeatherCardData {
  air_temp_c: number;
  track_temp_c: number;
  humidity_pct: number;
  rainfall: boolean;
  wind_speed_kmh: number;
  sessions: string[];
}

export interface QualifyingResult {
  position: number;
  driver: string;
  team: string;
  q3_time: string;
}

export interface QualifyingCardData {
  results: QualifyingResult[];
}

export interface PracticeCardData {
  session: string;
  drivers_analyzed: number;
  summary: string;
}

export interface AgentOutput {
  summary?: string;
  [key: string]: unknown;
}

// ---- Intake / Clarification ----

export interface ClarificationOption {
  value: string;
  label: string;
}

export interface ClarificationField {
  field: "season" | "race" | "team" | "driver" | string;
  label: string;
  prompt_hint?: string;
  options?: ClarificationOption[];
}

export interface ClarificationData {
  message: string;
  extracted: Record<string, string | number | null>;
  missing: ClarificationField[];
  mode?: string;
}

export type SSEEvent =
  | { type: "session_meta"; session_id: string; is_new: boolean }
  | { type: "progress"; step: string; message: string }
  | { type: "data_card"; card_type: string; data: unknown }
  | { type: "agent_start"; agent: string; intermediate?: boolean; label?: string }
  | { type: "agent_thinking"; agent: string; delta: string }
  | { type: "agent_text"; agent: string; delta: string }
  | { type: "agent_tool_call"; agent: string; tool: string; params: unknown }
  | { type: "agent_tool_result"; agent: string; tool: string; result: unknown }
  | { type: "agent_complete"; agent: string; output?: AgentOutput }
  | { type: "strategy_card"; strategy: StrategyData }
  | { type: "comparison_card"; comparison: ComparisonData }
  | {
      type: "clarification_needed";
      message: string;
      extracted: Record<string, string | number | null>;
      missing: ClarificationField[];
      mode?: string;
    }
  | { type: "guardrails_warning"; agent: string; warnings: string[] }
  | { type: "complete"; elapsed_s?: number; usage?: { input_tokens?: number; output_tokens?: number } }
  | { type: "error"; message: string };

export type MessageRole = "user" | "system" | "agent";

export interface ComparisonData {
  season: number;
  round: number;
  actual: {
    results?: { driver: string; position: number; total_time_seconds?: number }[];
    error?: string;
  };
  prediction: Record<string, unknown>;
  has_prediction: boolean;
  reward?: number;
  trace_id?: string;
}

export interface ToolActivity {
  tool: string;
  params?: unknown;
  result?: unknown;
  status: "calling" | "done";
}

export interface Feedback {
  type: "like" | "dislike";
  timestamp: string;
}

export interface ChatMessage {
  id: string;
  role: MessageRole;
  agent?: string;
  agentLabel?: string;
  content: string;
  thinking?: string;
  isStreaming?: boolean;
  isIntermediate?: boolean;
  dataCard?: { card_type: string; data: unknown };
  strategy?: StrategyData;
  comparison?: ComparisonData;
  clarification?: ClarificationData;
  guardrailsWarnings?: string[];
  toolActivity?: ToolActivity[];
  feedback?: Feedback;
}

// ---- 会话相关 ----

export interface SessionSummary {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  message_count: number;
}

export interface SessionDetail {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  messages: StoredMessage[];
}

export interface StoredMessage {
  id?: string;
  role: "user" | "assistant" | "system";
  content: string;
  timestamp: string;
  agent?: string;
  data_cards?: { card_type: string; data: unknown }[];
  strategy?: StrategyData;
  comparison?: ComparisonData;
  feedback?: Feedback;
}

// ---- 长期记忆（M1-4g）----

export type MemoryStatus = "active" | "pending" | "superseded" | "revoked";
export type MemoryKind = "preference" | "fact";
export type MemoryCleanupStatus = "done" | "pending" | "failed";
export type MemoryUpdateOutcome =
  | "effective"
  | "pending"
  | "unchanged"
  | "metadata_updated"
  | "rejected";

export interface MemoryEvidence {
  tool?: string;
  source?: string;
  called_at?: string;
  params?: unknown;
  result?: unknown;
}

export interface MemoryRecord {
  id: string;
  owner_id: string;
  entity: string;
  attribute: string;
  value: string;
  kind: MemoryKind;
  status: MemoryStatus;
  source: string;
  utterance: string | null;
  evidence: MemoryEvidence | null;
  conflict_with: string[];
  superseded_by: string | null;
  scope: Record<string, string | number>;
  source_session_id: string | null;
  created_at: string;
  updated_at: string;
  expires_at: string | null;
  expired: boolean;
}

export interface MemoryListResponse {
  enabled: boolean;
  memories: MemoryRecord[];
  cleanup: { status: MemoryCleanupStatus; pending_sessions: string[] };
}

export interface MemoryChangeResult {
  ok: boolean;
  action: "update" | "revoke";
  reason: string;
  memory_id: string | null;
  affected: string[];
  record: MemoryRecord | null;
  not_found: boolean;
  outcome: MemoryUpdateOutcome | "";
}

// 只提交改动过的字段；scope 与 expires_at 显式传 null 表示清空
export interface MemoryUpdatePayload {
  value?: string;
  scope?: Record<string, string | number> | null;
  expires_at?: string | null;
  utterance?: string;
  // 用户确认可以被替代的记录 id（M1-4k：目标范围已有不同偏好时必须明确确认）
  confirm_supersede?: string[];
}

let _msgId = 0;
export function nextMsgId(): string {
  return `msg_${++_msgId}_${Date.now()}`;
}