import { useCallback, useEffect, useRef, useState } from "react";
import { subscribeJobEvents, type JobSseEvent } from "@/api/sse";

export interface AttachJobOptions {
  /** 绑定所属批次 ID；切换批次时自动退订并清空当前视图进度。 */
  releaseId?: string | null;
  onComplete?: (payload: Record<string, unknown>, isActiveScope: boolean) => void;
  onJobError?: (message: string, isActiveScope: boolean) => void;
}

export interface JobStreamHandle {
  jobId: string | null;
  running: boolean;
  events: JobSseEvent[];
  error: string | null;
  attach: (jobId: string, opts?: AttachJobOptions) => void;
  reset: () => void;
}

/** 统一治理任务（sync / gate / baseline_refresh）SSE 订阅生命周期；按 scopeKey 隔离清理防跨批次串扰。 */
export function useJobStream(scopeKey?: string | null): JobStreamHandle {
  const [jobId, setJobId] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [events, setEvents] = useState<JobSseEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const unsubRef = useRef<(() => void) | null>(null);
  const tokenRef = useRef(0);
  const scopeRef = useRef<string | null | undefined>(undefined);

  const reset = useCallback(() => {
    tokenRef.current += 1;
    unsubRef.current?.();
    unsubRef.current = null;
    scopeRef.current = undefined;
    setJobId(null);
    setRunning(false);
    setEvents([]);
    setError(null);
  }, []);

  useEffect(() => {
    if (scopeKey !== undefined && scopeRef.current !== undefined && scopeRef.current !== scopeKey) reset();
  }, [scopeKey, reset]);

  useEffect(() => () => {
    tokenRef.current += 1;
    unsubRef.current?.();
    unsubRef.current = null;
  }, []);

  const attach = useCallback((nextJobId: string, opts: AttachJobOptions = {}) => {
    const token = ++tokenRef.current;
    unsubRef.current?.();
    scopeRef.current = opts.releaseId;
    setJobId(nextJobId);
    setRunning(true);
    setEvents([]);
    setError(null);
    unsubRef.current = subscribeJobEvents(nextJobId, {
      afterSeq: 0,
      onEvent: (ev) => {
        if (token === tokenRef.current) setEvents((p) => (p.some((x) => x.seq === ev.seq) ? p : [...p, ev]));
      },
      onComplete: (payload) => {
        const active = token === tokenRef.current;
        if (active) { unsubRef.current = null; setRunning(false); }
        opts.onComplete?.(payload, active);
      },
      onJobError: (err) => {
        const msg = `${err.error_type ?? "Error"}: ${err.message ?? "任务执行失败"}`;
        const active = token === tokenRef.current;
        if (active) { unsubRef.current = null; setRunning(false); setError(msg); }
        opts.onJobError?.(msg, active);
      },
    });
  }, []);

  return { jobId, running, events, error, attach, reset };
}
