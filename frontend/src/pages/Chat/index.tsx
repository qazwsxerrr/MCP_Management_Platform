import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useStream } from "@langchain/langgraph-sdk/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { chatApi } from "@/api/chat";
import { ChatConversation } from "./ChatConversation";
import { IdentityBar } from "./IdentityBar";
import { TracePanel } from "./TracePanel";
import {
  generateTraceId,
  groupMessagesIntoTurns,
  parseInterruptItem,
  type ChatConfigurable,
  type ChatGraphState,
  type ParsedInterrupt,
} from "./types";

const THREAD_STORAGE_KEY = "mcp_chat_thread_id";
const IDENTITY_STORAGE_KEY = "mcp_chat_identity";

interface StoredIdentity {
  userId: string;
  roles: string[];
}

function loadStoredIdentity(): StoredIdentity {
  try {
    const raw = sessionStorage.getItem(IDENTITY_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<StoredIdentity>;
      if (
        typeof parsed.userId === "string" &&
        parsed.userId.trim() &&
        Array.isArray(parsed.roles) &&
        parsed.roles.length > 0
      ) {
        return {
          userId: parsed.userId.trim(),
          roles: parsed.roles.map(String).filter(Boolean),
        };
      }
    }
  } catch {
    // ignore storage errors
  }
  return { userId: "u_common", roles: ["common"] };
}

function loadStoredThreadId(): string | null {
  try {
    const urlThread = new URLSearchParams(window.location.search).get("thread");
    if (urlThread && urlThread.trim()) return urlThread.trim();
    const saved = sessionStorage.getItem(THREAD_STORAGE_KEY);
    return saved && saved.trim() ? saved.trim() : null;
  } catch {
    return null;
  }
}

export function ChatPage() {
  const queryClient = useQueryClient();

  const initialIdentity = useMemo(loadStoredIdentity, []);
  const [userId, setUserId] = useState(initialIdentity.userId);
  const [roles, setRoles] = useState<string[]>(initialIdentity.roles);
  const [threadId, setThreadId] = useState<string | null>(loadStoredThreadId);
  const [selectedTurnIndex, setSelectedTurnIndex] = useState<number | null>(null);
  const [activeTraceId, setActiveTraceId] = useState<string | null>(null);
  const activeTraceIdRef = useRef<string | null>(null);
  const [fallbackInterrupts, setFallbackInterrupts] = useState<ParsedInterrupt[]>([]);

  const updateActiveTrace = useCallback((nextTraceId: string | null) => {
    activeTraceIdRef.current = nextTraceId;
    setActiveTraceId(nextTraceId);
  }, []);

  // 持久化当前身份，刷新后保持所选角色
  useEffect(() => {
    try {
      sessionStorage.setItem(
        IDENTITY_STORAGE_KEY,
        JSON.stringify({ userId: userId.trim() || "u_common", roles }),
      );
    } catch {
      // ignore
    }
  }, [userId, roles]);

  // 持久化当前 thread_id 到 sessionStorage 与 URL 查询参数，刷新后可恢复历史轮次与追踪
  const handleThreadIdChange = useCallback((nextId: string | null) => {
    setThreadId(nextId);
    try {
      if (nextId) {
        sessionStorage.setItem(THREAD_STORAGE_KEY, nextId);
      } else {
        sessionStorage.removeItem(THREAD_STORAGE_KEY);
      }
      const url = new URL(window.location.href);
      if (nextId) {
        url.searchParams.set("thread", nextId);
      } else {
        url.searchParams.delete("thread");
      }
      window.history.replaceState({}, "", url.toString());
    } catch {
      // ignore
    }
  }, []);

  // 1. 控制面 API (/api/*): 身份可见性与生效版本预览
  const normalizedUserId = userId.trim() || "u_common";
  const cleanRoles = useMemo(
    () => (roles.length > 0 ? roles : ["common"]),
    [roles],
  );

  const identityQuery = useQuery({
    queryKey: ["chat-identity-preview", normalizedUserId, cleanRoles.join(",")],
    queryFn: () =>
      chatApi.previewIdentity({
        user_id: normalizedUserId,
        roles: cleanRoles,
      }),
    staleTime: 0,
    refetchOnWindowFocus: true,
  });

  // 2. LangGraph Agent Server: 构建产物由统一平台 (:8000) 同源直连，Vite HMR 开发态经 /lg-api 代理至 :8000
  const apiUrl = useMemo(() => {
    const envBase = (import.meta.env.VITE_LANGGRAPH_API_URL as string | undefined)?.trim();
    if (envBase) {
      return envBase.startsWith("http")
        ? envBase.replace(/\/+$/, "")
        : `${window.location.origin}${envBase.startsWith("/") ? envBase : `/${envBase}`}`;
    }
    return import.meta.env.DEV
      ? `${window.location.origin}/lg-api`
      : window.location.origin;
  }, []);

  const stream = useStream<
    ChatGraphState,
    { ConfigurableType: ChatConfigurable }
  >({
    apiUrl,
    assistantId: "mcp_agent",
    threadId,
    onThreadId: (newId) => {
      handleThreadIdChange(newId);
    },
    onFinish: (state) => {
      // 从最终 ThreadState.tasks[].interrupts[] 同步中断态，确保与 LangGraph Checkpointer 完全对齐
      const taskIntrs = (state?.tasks ?? [])
        .flatMap((t) => t.interrupts ?? [])
        .map(parseInterruptItem)
        .filter((x): x is ParsedInterrupt => x !== null);
      setFallbackInterrupts(taskIntrs);

      // 中断挂起或本轮结束时立刻刷新右侧 call_log 追踪面板
      const tid = activeTraceIdRef.current;
      if (tid) {
        void queryClient.invalidateQueries({ queryKey: ["chat-trace", tid] });
      }
    },
    onError: (err) => {
      const msg = err instanceof Error ? err.message : String(err);
      toast.error(`对话流异常: ${msg}`);
    },
  });

  // 将消息列表按 HumanMessage 归组为多轮对话
  const turns = useMemo(
    () => groupMessagesIntoTurns(stream.messages ?? []),
    [stream.messages],
  );

  // 合并 stream.interrupts 与 state.tasks[].interrupts[]，按数组渲染
  const pendingInterrupts = useMemo<ParsedInterrupt[]>(() => {
    if (stream.isLoading) return [];
    const fromStream = (stream.interrupts ?? [])
      .map(parseInterruptItem)
      .filter((x): x is ParsedInterrupt => x !== null);
    if (fromStream.length > 0) return fromStream;
    return fallbackInterrupts;
  }, [stream.isLoading, stream.interrupts, fallbackInterrupts]);

  // 刷新页面恢复已有 threadId 时，也同步读取一次 threads.getState 的 tasks[].interrupts[]
  useEffect(() => {
    let cancelled = false;
    if (!threadId) {
      setFallbackInterrupts([]);
      return;
    }
    void stream.client.threads
      .getState<ChatGraphState>(threadId)
      .then((state) => {
        if (cancelled) return;
        const taskIntrs = (state?.tasks ?? [])
          .flatMap((t) => t.interrupts ?? [])
          .map(parseInterruptItem)
          .filter((x): x is ParsedInterrupt => x !== null);
        setFallbackInterrupts(taskIntrs);
      })
      .catch(() => {
        // 如果本地内存 LangGraph Server 已重启导致旧 thread_id 失效，则重置为空新会话
        if (!cancelled) {
          handleThreadIdChange(null);
          setFallbackInterrupts([]);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [threadId, stream.client, handleThreadIdChange]);

  // 当轮次数变化（发新消息或刷新恢复历史消息）时，自动选中最新轮次
  const prevTurnCountRef = useRef(0);
  useEffect(() => {
    if (turns.length === 0) {
      prevTurnCountRef.current = 0;
      setSelectedTurnIndex(null);
      if (!stream.isLoading) {
        updateActiveTrace(null);
      }
      return;
    }
    if (
      turns.length !== prevTurnCountRef.current ||
      selectedTurnIndex === null ||
      selectedTurnIndex >= turns.length
    ) {
      const latestIdx = turns.length - 1;
      setSelectedTurnIndex(latestIdx);
      const latestTrace = turns[latestIdx].traceId;
      if (latestTrace && latestTrace !== activeTraceIdRef.current) {
        updateActiveTrace(latestTrace);
      }
      prevTurnCountRef.current = turns.length;
    }
  }, [turns, selectedTurnIndex, stream.isLoading, updateActiveTrace]);

  // 确定当前右侧追踪面板展示的轮次与 trace_id
  const selectedTurn =
    selectedTurnIndex !== null && turns[selectedTurnIndex]
      ? turns[selectedTurnIndex]
      : turns.length > 0
        ? turns[turns.length - 1]
        : null;

  const viewedTraceId = selectedTurn?.traceId ?? activeTraceId;

  // 3. web_api (:8005): 按 trace_id 查询 PG call_log（三层缓存、分段耗时、diagnostics）
  const traceQuery = useQuery({
    queryKey: ["chat-trace", viewedTraceId],
    queryFn: () => chatApi.getTrace(viewedTraceId!),
    enabled: Boolean(viewedTraceId),
    staleTime: 0,
  });

  // 当进入中断态或流刚结束时，主动 refetch 当前 trace_id
  const wasLoadingRef = useRef(false);
  useEffect(() => {
    if (wasLoadingRef.current && !stream.isLoading && viewedTraceId) {
      void traceQuery.refetch();
    }
    wasLoadingRef.current = stream.isLoading;
  }, [stream.isLoading, viewedTraceId, traceQuery]);

  useEffect(() => {
    if (pendingInterrupts.length > 0 && viewedTraceId) {
      void traceQuery.refetch();
    }
  }, [pendingInterrupts.length, viewedTraceId, traceQuery]);

  // 发送新问题：每轮生成独立 trace_id，同时写入 config.configurable.trace_id 与用户消息 additional_kwargs.trace_id
  const handleSend = useCallback(
    (query: string) => {
      const traceId = generateTraceId();
      updateActiveTrace(traceId);
      setFallbackInterrupts([]);

      void stream.submit(
        {
          messages: [
            {
              type: "human",
              content: query,
              additional_kwargs: { trace_id: traceId },
            },
          ],
        },
        {
          config: {
            configurable: {
              user_id: normalizedUserId,
              roles: cleanRoles,
              trace_id: traceId,
              require_approval: true,
            },
          },
          streamMode: ["values", "messages", "updates"],
        },
      );
    },
    [stream, normalizedUserId, cleanRoles, updateActiveTrace],
  );

  // 提交审批决定（批准 / 拒绝）：JS 纯对象 command: { resume: { [intr.id]: { type, message? } } }，携带同一 trace_id
  const handleApprovalDecision = useCallback(
    (interruptId: string, approved: boolean, rejectReason?: string) => {
      const latestTurnTrace =
        turns.length > 0 ? turns[turns.length - 1].traceId : null;
      const resumeTraceId =
        latestTurnTrace ?? activeTraceIdRef.current ?? generateTraceId();
      updateActiveTrace(resumeTraceId);
      setFallbackInterrupts([]);

      const decision = approved
        ? { type: "approve" }
        : { type: "reject", message: rejectReason || "用户拒绝执行" };

      void stream.submit(undefined, {
        command: {
          resume: {
            [interruptId]: decision,
          },
        },
        config: {
          configurable: {
            user_id: normalizedUserId,
            roles: cleanRoles,
            trace_id: resumeTraceId,
            require_approval: true,
          },
        },
        streamMode: ["values", "messages", "updates"],
      });
    },
    [stream, turns, normalizedUserId, cleanRoles, updateActiveTrace],
  );

  // 新对话：重置 LangGraph thread_id，保留当前身份
  const handleNewChat = useCallback(() => {
    if (stream.isLoading) {
      void stream.stop();
    }
    handleThreadIdChange(null);
    stream.switchThread(null);
    setSelectedTurnIndex(null);
    setFallbackInterrupts([]);
    updateActiveTrace(null);
    prevTurnCountRef.current = 0;
  }, [stream, handleThreadIdChange, updateActiveTrace]);

  const handleSelectTurn = useCallback(
    (turnIndex: number) => {
      setSelectedTurnIndex(turnIndex);
      const t = turns[turnIndex];
      if (t?.traceId) {
        updateActiveTrace(t.traceId);
      }
    },
    [turns, updateActiveTrace],
  );

  return (
    <div className="flex flex-col gap-3.5 lg:h-[calc(100vh-6.25rem)] lg:min-h-[560px]">
      {/* 顶栏：标题 + 身份与版本切换条 */}
      <IdentityBar
        userId={userId}
        roles={roles}
        onChangeUserId={setUserId}
        onChangeRoles={setRoles}
        onApplyPreset={(uid, r) => {
          setUserId(uid);
          setRoles(r);
        }}
        onNewChat={handleNewChat}
        preview={identityQuery.data}
        isPreviewLoading={identityQuery.isFetching}
        previewError={identityQuery.error}
        onRefreshPreview={() => {
          void identityQuery.refetch();
        }}
        disabled={stream.isLoading}
      />

      {/* 左右双栏：对话区 + 本轮调用追踪 */}
      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 lg:grid-cols-12">
        <div className="min-h-[520px] lg:min-h-0 lg:col-span-7">
          <ChatConversation
            threadId={threadId}
            turns={turns}
            selectedTurnIndex={selectedTurnIndex}
            onSelectTurn={handleSelectTurn}
            pendingInterrupts={pendingInterrupts}
            isLoading={stream.isLoading}
            isThreadLoading={stream.isThreadLoading}
            error={stream.error}
            onSend={handleSend}
            onStop={() => {
              void stream.stop();
            }}
            onApprovalDecision={handleApprovalDecision}
          />
        </div>

        <div className="min-h-[460px] lg:min-h-0 lg:col-span-5">
          <TracePanel
            traceId={viewedTraceId}
            turn={selectedTurn}
            traceData={traceQuery.data}
            isTraceLoading={traceQuery.isFetching}
            traceError={traceQuery.error}
            onRefreshTrace={() => {
              if (viewedTraceId) {
                void traceQuery.refetch();
              }
            }}
            pendingInterrupts={pendingInterrupts}
          />
        </div>
      </div>
    </div>
  );
}
