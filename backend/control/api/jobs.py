"""异步治理任务管理与可断线重放 SSE 事件中心（支持 Last-Event-ID 续传与同服务并发互斥）。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from loguru import logger

JobType = Literal["sync", "gate", "baseline_refresh"]
JobStatus = Literal["running", "completed", "failed"]
EventEmitFn = Callable[[dict[str, Any]], Awaitable[None]]
JobRunnerFn = Callable[[EventEmitFn], Awaitable[dict[str, Any]]]


class JobConflictError(Exception):
    """同一互斥目标已有正在运行的任务时抛出。"""

    def __init__(self, message: str, running_job_id: str) -> None:
        super().__init__(message)
        self.running_job_id = running_job_id


@dataclass
class GovernanceJob:
    job_id: str
    job_type: JobType
    target: str
    status: JobStatus = "running"
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    error: dict[str, str] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    exclusive_key: str | None = None
    release_id: str | None = None
    condition: asyncio.Condition = field(default_factory=asyncio.Condition, repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def to_summary(self, *, include_result: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "target": self.target,
            "release_id": self.release_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "events_count": len(self.events),
            "events_url": f"/api/jobs/{self.job_id}/events",
        }
        if include_result:
            out["result"] = self.result
        return out


class GovernanceJobManager:
    """托管导入同步、发布前评测、基线刷新等长耗时任务并支持多订阅者实时/重放 SSE。"""

    def __init__(self, *, max_history: int = 100) -> None:
        self._jobs: dict[str, GovernanceJob] = {}
        self._active_keys: dict[str, str] = {}
        self._max_history = max_history

    def start_job(
        self,
        *,
        job_type: JobType,
        target: str,
        runner: JobRunnerFn,
        exclusive_key: str | None = None,
        release_id: str | None = None,
        job_id: str | None = None,
    ) -> GovernanceJob:
        if exclusive_key and exclusive_key in self._active_keys:
            running_id = self._active_keys[exclusive_key]
            existing = self._jobs.get(running_id)
            if existing is not None and existing.status == "running":
                raise JobConflictError(f"目标 {target} 已有运行中的任务 ({running_id})", running_id)
            self._active_keys.pop(exclusive_key, None)

        resolved_job_id = job_id or f"job_{job_type}_{uuid.uuid4().hex[:10]}"
        job = GovernanceJob(
            job_id=resolved_job_id, job_type=job_type, target=target, exclusive_key=exclusive_key, release_id=release_id
        )
        self._jobs[resolved_job_id] = job
        if exclusive_key:
            self._active_keys[exclusive_key] = resolved_job_id

        job.task = asyncio.create_task(self._execute(job, runner), name=resolved_job_id)
        return job

    def running_job_ids(self) -> set[str]:
        return {jid for jid, j in self._jobs.items() if j.status == "running"}

    def _prune_history(self) -> None:
        if len(self._jobs) <= self._max_history:
            return
        finished_ids = [jid for jid, j in self._jobs.items() if j.status != "running"]
        for jid in finished_ids[: max(0, len(self._jobs) - self._max_history)]:
            self._jobs.pop(jid, None)

    async def _append_event(self, job: GovernanceJob, raw_event: dict[str, Any]) -> None:
        async with job.condition:
            seq = len(job.events) + 1
            payload = raw_event.get("payload") or {}
            if job.release_id is None and isinstance(payload, dict) and payload.get("release_id"):
                job.release_id = str(payload["release_id"])
            enriched = {
                "seq": seq,
                "event": str(raw_event.get("event") or "log"),
                "step": raw_event.get("step"),
                "message": str(raw_event.get("message") or ""),
                "timestamp": raw_event.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                "payload": payload,
            }
            job.events.append(enriched)
            job.condition.notify_all()

    async def _execute(self, job: GovernanceJob, runner: JobRunnerFn) -> None:
        async def _emit(ev: dict[str, Any]) -> None:
            await self._append_event(job, ev)

        try:
            result = await runner(_emit)
            job.result = result
            job.status = "completed"
            job.finished_at = datetime.now(timezone.utc).isoformat()
            if job.job_type == "sync" and isinstance(result, dict) and result.get("skipped") and not job.release_id:
                self._jobs.pop(job.job_id, None)
                return
            await self._append_event(
                job,
                {
                    "event": "job_complete",
                    "step": None,
                    "message": "任务执行完成",
                    "payload": result,
                },
            )
        except asyncio.CancelledError:
            job.status = "failed"
            job.finished_at = datetime.now(timezone.utc).isoformat()
            job.error = {"error_type": "CancelledError", "message": "任务已取消"}
            raise
        except Exception as exc:
            logger.exception("治理任务执行失败 [job_id={}, type={}, target={}]", job.job_id, job.job_type, job.target)
            err = {"error_type": type(exc).__name__, "message": str(exc)}
            job.error = err
            job.status = "failed"
            job.finished_at = datetime.now(timezone.utc).isoformat()
            await self._append_event(
                job,
                {
                    "event": "job_error",
                    "step": None,
                    "message": f"{err['error_type']}: {err['message']}",
                    "payload": err,
                },
            )
        finally:
            self._prune_history()
            if job.exclusive_key and self._active_keys.get(job.exclusive_key) == job.job_id:
                self._active_keys.pop(job.exclusive_key, None)
            async with job.condition:
                job.condition.notify_all()

    def get_job(self, job_id: str) -> GovernanceJob | None:
        return self._jobs.get(job_id)

    def list_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        ordered = list(reversed(self._jobs.values()))[: max(1, limit)]
        return [j.to_summary(include_result=False) for j in ordered]

    async def iter_events(self, job_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"未找到任务: {job_id}")
        cursor = max(0, after_seq)
        while True:
            async with job.condition:
                while cursor >= len(job.events) and job.status == "running":
                    await job.condition.wait()
                batch = job.events[cursor:]
                done = job.status != "running"
            for ev in batch:
                cursor = ev["seq"]
                yield ev
            if done and cursor >= len(job.events):
                break

    async def shutdown(self) -> None:
        tasks = [j.task for j in self._jobs.values() if j.task is not None and not j.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
