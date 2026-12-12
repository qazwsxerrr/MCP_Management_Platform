export interface JobSseEvent {
  seq: number;
  event: string;
  step: number | null;
  message: string;
  timestamp: string;
  payload: Record<string, unknown>;
}

const KNOWN_JOB_EVENTS = [
  "log",
  "step_start",
  "downstream_fetched",
  "tool_llm_start",
  "tool_processed",
  "embedding_start",
  "embedding_done",
  "snapshot_staged",
  "gate_cold_start_check",
  "eval_cache_check",
  "eval_llm_capture_done",
  "eval_replay_start",
  "eval_replay_progress",
  "gate_decision",
  "job_complete",
  "job_error",
] as const;

export interface SubscribeJobEventsOptions {
  afterSeq?: number;
  onEvent: (event: JobSseEvent) => void;
  onComplete?: (payload: Record<string, unknown>, event: JobSseEvent) => void;
  onJobError?: (error: { error_type?: string; message?: string }, event: JobSseEvent) => void;
  onConnectionError?: (err: Event) => void;
}

/**
 * 使用浏览器原生 EventSource 订阅治理任务 SSE 流：
 * - 断线时由浏览器自动携带 Last-Event-ID 续传，后端按 seq 精准重放不丢事件；
 * - 页面刷新时传入 afterSeq=0 可从后端任务缓冲区完整重放历史事件并继续监听实时流；
 * - 收到 job_complete / job_error 终态事件后立即 close，避免无效重连。
 */
export function subscribeJobEvents(jobId: string, opts: SubscribeJobEventsOptions): () => void {
  const afterSeq = opts.afterSeq ?? 0;
  const qs = afterSeq > 0 ? `?after_seq=${afterSeq}` : "";
  const url = `/api/jobs/${encodeURIComponent(jobId)}/events${qs}`;
  const es = new EventSource(url);
  const seenSeq = new Set<number>();
  let closed = false;

  const close = () => {
    if (!closed) {
      closed = true;
      es.close();
    }
  };

  const handleMessage = (raw: MessageEvent) => {
    if (closed) return;
    let parsed: JobSseEvent;
    try {
      parsed = JSON.parse(raw.data) as JobSseEvent;
    } catch {
      return;
    }
    if (typeof parsed.seq === "number") {
      if (seenSeq.has(parsed.seq)) return;
      seenSeq.add(parsed.seq);
    }
    opts.onEvent(parsed);

    if (parsed.event === "job_complete") {
      close();
      opts.onComplete?.(parsed.payload ?? {}, parsed);
    } else if (parsed.event === "job_error") {
      close();
      opts.onJobError?.(
        parsed.payload as { error_type?: string; message?: string },
        parsed,
      );
    }
  };

  for (const eventName of KNOWN_JOB_EVENTS) {
    es.addEventListener(eventName, handleMessage as EventListener);
  }
  es.onmessage = handleMessage;

  es.onerror = (err) => {
    if (!closed) {
      opts.onConnectionError?.(err);
    }
  };

  return close;
}
