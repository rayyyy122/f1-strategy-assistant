import { useCallback, useEffect, useMemo, useState } from "react";
import { AlertTriangle, Brain, Pencil, RefreshCw, Undo2, X } from "lucide-react";
import type {
  MemoryListResponse,
  MemoryRecord,
  MemoryStatus,
  MemoryUpdateOutcome,
  MemoryUpdatePayload,
} from "../types";
import { listMemories, MemoryConflictError, revokeMemory, updateMemory } from "../utils/api";

interface MemoryPanelProps {
  onClose: () => void;
}

type Tone = "success" | "warning" | "info" | "error";

interface Notice {
  tone: Tone;
  text: string;
}

const STATUS_META: Record<MemoryStatus, { label: string; cls: string }> = {
  active: { label: "已生效", cls: "border-emerald-500/30 bg-emerald-500/15 text-emerald-300" },
  pending: { label: "待核", cls: "border-amber-500/30 bg-amber-500/15 text-amber-300" },
  superseded: { label: "已替代", cls: "border-zinc-700 bg-zinc-800 text-zinc-400" },
  revoked: { label: "已撤销", cls: "border-zinc-700 bg-zinc-800 text-zinc-500" },
};

// 生效与待核的排前面，已替代与已撤销的排后面
const STATUS_ORDER: Record<MemoryStatus, number> = {
  active: 0,
  pending: 1,
  superseded: 2,
  revoked: 3,
};

const TONE_CLS: Record<Tone, string> = {
  success: "border-emerald-500/30 bg-emerald-500/10 text-emerald-200",
  warning: "border-amber-500/30 bg-amber-500/10 text-amber-200",
  info: "border-zinc-700 bg-zinc-900 text-zinc-300",
  error: "border-red-500/40 bg-red-500/10 text-red-200",
};

function scopeText(scope: Record<string, string | number>): string {
  const parts: string[] = [];
  if (scope.season !== undefined && scope.season !== null) parts.push(String(scope.season));
  if (scope.round !== undefined && scope.round !== null) parts.push(`R${scope.round}`);
  for (const [key, value] of Object.entries(scope)) {
    if (key !== "season" && key !== "round") parts.push(`${key}=${value}`);
  }
  return parts.join(" ");
}

function scopeKey(scope: Record<string, string | number>): string {
  return JSON.stringify(Object.entries(scope).sort(([a], [b]) => a.localeCompare(b)));
}

function formatDateTime(text: string | null | undefined): string {
  if (!text) return "未知";
  return text.replace("T", " ").slice(0, 16);
}

function expiryDay(text: string | null): string {
  return text ? text.slice(0, 10) : "";
}

function outcomeTone(outcome: MemoryUpdateOutcome | ""): Tone {
  if (outcome === "effective" || outcome === "metadata_updated") return "success";
  if (outcome === "pending") return "warning";
  if (outcome === "rejected") return "error";
  return "info";
}

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

// ---- 编辑表单：只提交改动过的字段 ----

interface MemoryEditorProps {
  record: MemoryRecord;
  busy: boolean;
  // 返回会被替代的记录（目标范围已有不同偏好），由表单展示并等用户确认；否则返回 null
  onSubmit: (payload: MemoryUpdatePayload) => Promise<MemoryRecord[] | null>;
  onCancel: () => void;
}

function MemoryEditor({ record, busy, onSubmit, onCancel }: MemoryEditorProps) {
  const [value, setValue] = useState(record.value);
  const [season, setSeason] = useState(
    record.scope.season !== undefined && record.scope.season !== null
      ? String(record.scope.season)
      : "",
  );
  const [round, setRound] = useState(
    record.scope.round !== undefined && record.scope.round !== null
      ? String(record.scope.round)
      : "",
  );
  const [expires, setExpires] = useState(expiryDay(record.expires_at));
  const [problem, setProblem] = useState("");
  const [conflict, setConflict] = useState<MemoryRecord[]>([]);
  const [pendingPayload, setPendingPayload] = useState<MemoryUpdatePayload | null>(null);

  // 表单里的赛季 / 轮次换算成范围；填错时 error 非空
  const parsedScope = (() => {
    const nextScope: Record<string, string | number> = { ...record.scope };
    const dims = [
      ["season", season, "赛季"],
      ["round", round, "轮次"],
    ] as const;
    for (const [key, text, label] of dims) {
      const trimmed = text.trim();
      if (!trimmed) {
        delete nextScope[key];
        continue;
      }
      const parsed = Number(trimmed);
      if (!Number.isInteger(parsed) || parsed < 0) {
        return { scope: nextScope, error: `${label}必须是非负整数` };
      }
      nextScope[key] = parsed;
    }
    return { scope: nextScope, error: "" };
  })();
  const { scope: nextScope, error: scopeError } = parsedScope;
  const unchanged =
    value.trim() === record.value &&
    scopeKey(nextScope) === scopeKey(record.scope) &&
    expires === expiryDay(record.expires_at);
  // 待核记录原样提交就是明确确认这个值（M1-4m）：不用改文本，按钮直接变成「确认此值」
  const canConfirm = record.status === "pending" && unchanged && !scopeError;

  const submit = async (payload: MemoryUpdatePayload) => {
    const conflicts = await onSubmit(payload);
    if (conflicts && conflicts.length > 0) {
      // 目标范围已有不同偏好：展示会被替代的记录，等用户确认或取消（M1-4k）
      setConflict(conflicts);
      setPendingPayload(payload);
      setProblem("");
    }
  };

  const handleSave = () => {
    const nextValue = value.trim();
    if (!nextValue) {
      setProblem("值不能为空");
      return;
    }
    if (scopeError) {
      setProblem(scopeError);
      return;
    }

    const payload: MemoryUpdatePayload = {};
    if (nextValue !== record.value) payload.value = nextValue;
    if (scopeKey(nextScope) !== scopeKey(record.scope)) {
      payload.scope = Object.keys(nextScope).length ? nextScope : null;
    }
    if (expires !== expiryDay(record.expires_at)) {
      payload.expires_at = expires ? `${expires}T23:59:59` : null;
    }
    if (Object.keys(payload).length === 0) {
      if (record.status === "pending") {
        // 待核记录：原样提交原值，由服务端确认（比赛事实仍要经服务端核验）
        setProblem("");
        void submit({ value: record.value });
        return;
      }
      setProblem("没有改动，无需保存");
      return;
    }
    setProblem("");
    void submit(payload);
  };

  const inputCls =
    "mt-1 w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-xs text-white " +
    "focus:border-red-500 focus:outline-none disabled:opacity-50";

  return (
    <div className="mt-3 space-y-2 border-t border-zinc-800 pt-3">
      <label className="block text-[11px] text-zinc-500">
        值
        <input
          value={value}
          onChange={(e) => setValue(e.target.value)}
          disabled={busy}
          className={inputCls}
        />
      </label>
      <div className="grid grid-cols-2 gap-2">
        <label className="block text-[11px] text-zinc-500">
          赛季（留空为不限）
          <input
            value={season}
            onChange={(e) => setSeason(e.target.value)}
            inputMode="numeric"
            placeholder="不限"
            disabled={busy}
            className={inputCls}
          />
        </label>
        <label className="block text-[11px] text-zinc-500">
          轮次（留空为不限）
          <input
            value={round}
            onChange={(e) => setRound(e.target.value)}
            inputMode="numeric"
            placeholder="不限"
            disabled={busy}
            className={inputCls}
          />
        </label>
      </div>
      <label className="block text-[11px] text-zinc-500">
        有效期至（含当天；留空为长期有效）
        <span className="mt-1 flex items-center gap-2">
          <input
            type="date"
            value={expires}
            onChange={(e) => setExpires(e.target.value)}
            disabled={busy}
            className={inputCls}
          />
          {expires && (
            <button
              type="button"
              onClick={() => setExpires("")}
              disabled={busy}
              className="shrink-0 rounded border border-zinc-700 px-2 py-1.5 text-[11px] text-zinc-400 hover:bg-zinc-800"
            >
              清除
            </button>
          )}
        </span>
      </label>
      <p className="text-[11px] text-zinc-600">
        改适用范围会把这条记忆移到新范围，原范围不再生效。
      </p>
      {record.status === "pending" && (
        <p className="text-[11px] text-amber-300/90">
          这条记忆待核：确认此值后它会生效，其余冲突值标记为已替代。
        </p>
      )}
      {conflict.length > 0 && (
        <div className="rounded border border-amber-500/30 bg-amber-500/10 p-2 text-[11px]">
          <p className="text-amber-200">目标范围已有不同的偏好。确认后下列记录会被替代：</p>
          <ul className="mt-1 space-y-1 text-zinc-300">
            {conflict.map((r) => (
              <li key={r.id}>
                {r.entity}
                {r.attribute ? ` 的 ${r.attribute}` : ""} = {r.value}（
                {scopeText(r.scope) || "未限定"}，来源会话 {r.source_session_id || "未知"}）
              </li>
            ))}
          </ul>
          <div className="mt-2 flex items-center gap-2">
            <button
              onClick={() =>
                pendingPayload &&
                void submit({ ...pendingPayload, confirm_supersede: conflict.map((r) => r.id) })
              }
              disabled={busy || !pendingPayload}
              className="rounded bg-amber-600 px-2 py-1 text-white hover:bg-amber-500 disabled:opacity-50"
            >
              {busy ? "处理中..." : "确认替代并保存"}
            </button>
            <button
              onClick={() => {
                setConflict([]);
                setPendingPayload(null);
              }}
              disabled={busy}
              className="rounded border border-zinc-700 px-2 py-1 text-zinc-300 hover:bg-zinc-800"
            >
              取消
            </button>
          </div>
        </div>
      )}
      {problem && <p className="text-[11px] text-amber-300">{problem}</p>}
      <div className="flex items-center gap-2">
        <button
          onClick={handleSave}
          disabled={busy}
          className="rounded bg-red-600 px-3 py-1 text-xs text-white hover:bg-red-500 disabled:opacity-50"
        >
          {busy ? "保存中..." : canConfirm ? "确认此值" : "保存"}
        </button>
        <button
          onClick={onCancel}
          disabled={busy}
          className="rounded border border-zinc-700 px-3 py-1 text-xs text-zinc-300 hover:bg-zinc-800"
        >
          取消
        </button>
      </div>
    </div>
  );
}

// ---- 单条记忆 ----

interface MemoryCardProps {
  record: MemoryRecord;
  editing: boolean;
  confirming: boolean;
  busy: boolean;
  onEdit: () => void;
  onCancelEdit: () => void;
  onSubmit: (payload: MemoryUpdatePayload) => Promise<MemoryRecord[] | null>;
  onAskRevoke: () => void;
  onCancelRevoke: () => void;
  onRevoke: () => void;
}

function MemoryCard({
  record,
  editing,
  confirming,
  busy,
  onEdit,
  onCancelEdit,
  onSubmit,
  onAskRevoke,
  onCancelRevoke,
  onRevoke,
}: MemoryCardProps) {
  const meta = STATUS_META[record.status];
  const editable = record.status === "active" || record.status === "pending";
  const showExpired = record.expired && record.status === "active";
  const evidence = record.evidence;

  return (
    <div className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-3">
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="text-sm leading-snug break-words">
            <span className="font-medium text-white">{record.entity}</span>
            {record.attribute && <span className="text-zinc-500"> 的 {record.attribute}</span>}
            <span className="text-zinc-500"> = </span>
            <span
              className={
                record.status === "revoked" ? "text-zinc-500 line-through" : "text-zinc-100"
              }
            >
              {record.value}
            </span>
          </div>
          <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px]">
            <span className={`rounded border px-1.5 py-0.5 ${meta.cls}`}>{meta.label}</span>
            {showExpired && (
              <span className="rounded border border-zinc-700 bg-zinc-800 px-1.5 py-0.5 text-zinc-400">
                已过期
              </span>
            )}
            <span className="rounded border border-zinc-800 px-1.5 py-0.5 text-zinc-400">
              {record.kind === "fact" ? "比赛事实" : "个人偏好"}
            </span>
          </div>
        </div>
        {editable && !editing && !confirming && (
          <div className="flex shrink-0 items-center gap-1">
            <button
              onClick={onEdit}
              disabled={busy}
              title="修改"
              className="rounded p-1.5 text-zinc-500 hover:bg-zinc-800 hover:text-white disabled:opacity-50"
            >
              <Pencil size={14} />
            </button>
            <button
              onClick={onAskRevoke}
              disabled={busy}
              title="撤销"
              className="rounded p-1.5 text-zinc-500 hover:bg-zinc-800 hover:text-red-400 disabled:opacity-50"
            >
              <Undo2 size={14} />
            </button>
          </div>
        )}
      </div>

      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[11px]">
        <dt className="text-zinc-600">适用范围</dt>
        <dd className="text-zinc-300">{scopeText(record.scope) || "未限定"}</dd>
        <dt className="text-zinc-600">来源会话</dt>
        <dd className="break-all text-zinc-300">{record.source_session_id || "未知"}</dd>
        <dt className="text-zinc-600">写入时间</dt>
        <dd className="text-zinc-300">{formatDateTime(record.created_at)}</dd>
        <dt className="text-zinc-600">有效期</dt>
        <dd className="text-zinc-300">
          {record.expires_at ? `至 ${record.expires_at.slice(0, 10)}` : "长期有效"}
          {showExpired ? "（已过期，不再注入）" : ""}
        </dd>
        {record.kind === "fact" && (
          <>
            <dt className="text-zinc-600">核验证据</dt>
            <dd className="text-zinc-300">
              {evidence
                ? `${evidence.tool || "未知工具"}（${evidence.source || "未知来源"}），核验 ${formatDateTime(evidence.called_at)}`
                : "无"}
            </dd>
          </>
        )}
        {record.utterance && (
          <>
            <dt className="text-zinc-600">原话</dt>
            <dd className="break-words text-zinc-400">{record.utterance}</dd>
          </>
        )}
      </dl>

      {confirming && (
        <div className="mt-3 flex items-center gap-2 border-t border-zinc-800 pt-3 text-xs">
          <span className="text-zinc-400">撤销后不再注入，记录仍可查看。</span>
          <button
            onClick={onRevoke}
            disabled={busy}
            className="ml-auto rounded bg-red-600 px-3 py-1 text-white hover:bg-red-500 disabled:opacity-50"
          >
            {busy ? "撤销中..." : "确认撤销"}
          </button>
          <button
            onClick={onCancelRevoke}
            disabled={busy}
            className="rounded border border-zinc-700 px-3 py-1 text-zinc-300 hover:bg-zinc-800"
          >
            取消
          </button>
        </div>
      )}

      {editing && (
        <MemoryEditor record={record} busy={busy} onSubmit={onSubmit} onCancel={onCancelEdit} />
      )}
    </div>
  );
}

// ---- 面板 ----

export function MemoryPanel({ onClose }: MemoryPanelProps) {
  const [data, setData] = useState<MemoryListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [confirmRevokeId, setConfirmRevokeId] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      setData(await listMemories());
    } catch (err) {
      setLoadError(errorText(err, "读取长期记忆失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  // 挂载时从服务端读一次；面板只在打开时挂载，所以每次打开看到的都是服务端当前状态
  useEffect(() => {
    let cancelled = false;
    listMemories()
      .then((result) => {
        if (!cancelled) setData(result);
      })
      .catch((err: unknown) => {
        if (!cancelled) setLoadError(errorText(err, "读取长期记忆失败"));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const memories = useMemo(() => {
    const list = data?.memories ?? [];
    return [...list].sort((a, b) => {
      const byStatus = STATUS_ORDER[a.status] - STATUS_ORDER[b.status];
      if (byStatus !== 0) return byStatus;
      return (b.created_at || "").localeCompare(a.created_at || "");
    });
  }, [data]);

  const handleUpdate = async (
    record: MemoryRecord,
    payload: MemoryUpdatePayload,
  ): Promise<MemoryRecord[] | null> => {
    setBusyId(record.id);
    try {
      const result = await updateMemory(record.id, payload);
      setNotice({ tone: outcomeTone(result.outcome), text: result.reason });
      setEditingId(null);
      return null;
    } catch (err) {
      if (err instanceof MemoryConflictError) {
        return err.conflict; // 交给编辑表单展示，等用户确认或取消
      }
      setNotice({ tone: "error", text: errorText(err, "更新失败") });
      return null;
    } finally {
      setBusyId(null);
      await load(); // 成功或失败都重新读一遍，界面与服务端保持一致
    }
  };

  const handleRevoke = async (record: MemoryRecord) => {
    setBusyId(record.id);
    try {
      const result = await revokeMemory(record.id);
      setNotice({ tone: "success", text: result.reason });
      setConfirmRevokeId(null);
    } catch (err) {
      setNotice({ tone: "error", text: errorText(err, "撤销失败") });
    } finally {
      setBusyId(null);
      await load();
    }
  };

  const cleanup = data?.enabled ? data.cleanup : null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/60" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-label="长期记忆"
        className="flex h-full w-full max-w-xl flex-col border-l border-zinc-800 bg-zinc-950 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 border-b border-zinc-900 px-4 py-3">
          <span
            className="inline-block h-5 w-1 rounded-sm"
            style={{ backgroundColor: "#E10600" }}
          />
          <h2 className="text-sm font-semibold text-white">长期记忆</h2>
          {data && <span className="text-xs text-zinc-500">{data.memories.length} 条</span>}
          <button
            onClick={() => void load()}
            disabled={loading}
            title="刷新"
            className="ml-auto rounded p-1.5 text-zinc-500 hover:bg-zinc-800 hover:text-white disabled:opacity-50"
          >
            <RefreshCw size={15} className={loading ? "animate-spin" : ""} />
          </button>
          <button
            onClick={onClose}
            title="关闭"
            className="rounded p-1.5 text-zinc-500 hover:bg-zinc-800 hover:text-white"
          >
            <X size={16} />
          </button>
        </div>

        <div className="flex-1 space-y-3 overflow-y-auto p-4">
          {notice && (
            <div className={`rounded-lg border px-3 py-2 text-xs ${TONE_CLS[notice.tone]}`}>
              {notice.text}
            </div>
          )}

          {cleanup && cleanup.status !== "done" && (
            <div
              className={`rounded-lg border px-3 py-2 text-xs ${
                cleanup.status === "failed" ? TONE_CLS.warning : TONE_CLS.info
              }`}
            >
              {cleanup.status === "failed"
                ? `有 ${cleanup.pending_sessions.length} 个会话的记忆清理重试失败，点右上角刷新会再试。`
                : `有 ${cleanup.pending_sessions.length} 个会话的记忆清理还在排队，刷新会再试。`}
            </div>
          )}

          {loadError && (
            <div className="rounded-lg border border-red-500/40 bg-red-500/10 p-3 text-xs text-red-200">
              <div className="flex items-center gap-1.5">
                <AlertTriangle size={14} />
                <span>读取长期记忆失败</span>
              </div>
              <div className="mt-1 text-red-300/80">{loadError}</div>
              <button
                onClick={() => void load()}
                className="mt-2 rounded border border-red-500/40 px-2 py-1 text-[11px] hover:bg-red-500/20"
              >
                重试
              </button>
            </div>
          )}

          {!data && loading && <div className="py-6 text-center text-xs text-zinc-600">加载中...</div>}

          {data && !data.enabled && (
            <div className="rounded-lg border border-zinc-800 bg-zinc-900/60 p-4 text-xs leading-relaxed text-zinc-400">
              长期记忆功能当前未开启。开启后，助手才能跨会话记住你的纠正。
            </div>
          )}

          {data && data.enabled && memories.length === 0 && !loading && !loadError && (
            <div className="flex flex-col items-center gap-2 py-8 text-center text-xs leading-relaxed text-zinc-600">
              <Brain size={20} />
              <span>还没有长期记忆。</span>
              <span>
                在对话里明确纠正就会记下来，例如「以后我说红牛，指的是 Red Bull Racing」。
              </span>
            </div>
          )}

          {data?.enabled &&
            memories.map((record) => (
              <MemoryCard
                key={record.id}
                record={record}
                editing={editingId === record.id}
                confirming={confirmRevokeId === record.id}
                busy={busyId === record.id}
                onEdit={() => {
                  setConfirmRevokeId(null);
                  setEditingId(record.id);
                }}
                onCancelEdit={() => setEditingId(null)}
                onSubmit={(payload) => handleUpdate(record, payload)}
                onAskRevoke={() => {
                  setEditingId(null);
                  setConfirmRevokeId(record.id);
                }}
                onCancelRevoke={() => setConfirmRevokeId(null)}
                onRevoke={() => void handleRevoke(record)}
              />
            ))}
        </div>

        <div className="border-t border-zinc-900 px-4 py-2 text-[11px] leading-relaxed text-zinc-600">
          只显示你自己的记忆。待核的记录不会注入，直到你明确确认；撤销后新会话不再注入。
        </div>
      </div>
    </div>
  );
}
