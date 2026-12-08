"""Per-sub-agent orchestration telemetry.

The session metrics in ``_metrics.py`` are deliberately cumulative: they
answer "what did this session cost".  Orchestration needs a second,
parallel attribution: which child produced which tokens, latency, tool
traffic, and parent-context payload.  This module keeps that ledger.

It is **attribution, not additional accounting**.  Child usage already
lands in the active session metrics through ``_record_usage``; adding it to
the session again here would double-count.  Per-job counters are isolated
by a lock-protected registry keyed by job id and a thread-local current
job, mirroring ``_state._METRICS_TLS``.

All entry points are best-effort and cheap.  Telemetry must never break a
model call, tool call, or spawn.
"""
from __future__ import annotations

import threading
import time
from typing import Any

_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_CURRENT = threading.local()


def _now() -> float:
    return time.time()


def current_job() -> str | None:
    """Job id whose model/tool calls this thread is executing, if any."""
    return getattr(_CURRENT, "job_id", None)


def _set_current(job_id: str | None) -> str | None:
    prev = getattr(_CURRENT, "job_id", None)
    if job_id is None:
        _CURRENT.__dict__.pop("job_id", None)
    else:
        _CURRENT.job_id = job_id
    return prev


def start(job_id: str, *, parent_job: str | None = None,
          tier: str = "read", model: str | None = None) -> None:
    """Create a job's ledger entry.  Idempotent for a reused id."""
    if not job_id:
        return
    with _LOCK:
        _JOBS[job_id] = {
            "job_id": job_id,
            "parent_job": parent_job,
            "tier": tier,
            "model": model,
            "started_at": _now(),
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "reasoning_tokens": 0,
            "api_calls": 0,
            "estimated_calls": 0,
            "tool_calls": 0,
            "tool_errors": 0,
            "tool_result_bytes": 0,
            "report_bytes": 0,
            "injected_bytes": 0,
            "report_read_bytes": 0,
        }


def finish(job_id: str, *, status: str = "", turns: int = 0,
           elapsed_ms: float | None = None) -> dict[str, Any] | None:
    """Close a job and return an immutable-ish snapshot for logging.

    The registry entry is retained so the parent can render a completed
    fan-out, but it is bounded by the caller's job-record eviction policy.
    """
    if not job_id:
        return None
    with _LOCK:
        rec = _JOBS.get(job_id)
        if rec is None:
            return None
        rec["status"] = status
        rec["turns"] = int(turns or 0)
        rec["elapsed_ms"] = (round(float(elapsed_ms), 3)
                             if elapsed_ms is not None else
                             round((_now() - rec["started_at"]) * 1000.0, 3))
        rec["finished_at"] = _now()
        return dict(rec)


def bind(job_id: str | None) -> str | None:
    """Bind the current thread's calls to ``job_id``; return the prior id."""
    return _set_current(job_id)


def restore(previous: str | None) -> None:
    _set_current(previous)


def _defaults(job_id: str) -> dict[str, Any]:
    return {"job_id": job_id, "parent_job": None, "tier": "", "model": None,
            "started_at": _now(), "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "reasoning_tokens": 0, "api_calls": 0,
            "estimated_calls": 0, "tool_calls": 0, "tool_errors": 0,
            "tool_result_bytes": 0, "report_bytes": 0, "injected_bytes": 0,
            "report_read_bytes": 0}


def _fold(job_id: str, fields: dict[str, Any]) -> None:
    with _LOCK:
        rec = _JOBS.get(job_id)
        if rec is None:
            # Attribution arriving before start() (e.g. the parent's
            # __report__ read ledger): create the default entry rather than
            # dropping the observation.
            rec = _JOBS[job_id] = _defaults(job_id)
        for key, value in fields.items():
            if key in rec:
                rec[key] += value


def note_model(delta: dict[str, Any] | None) -> None:
    """Attribute one settled model call to the current job (if any)."""
    if not delta:
        return
    job_id = current_job()
    if not job_id:
        return
    fields = {
        "input_tokens": int(delta.get("input_tokens") or 0),
        "output_tokens": int(delta.get("output_tokens") or 0),
        "cache_read_tokens": max(0, int(delta.get("cache_read_tokens") or 0)),
        "reasoning_tokens": int(delta.get("reasoning_tokens") or 0),
        "api_calls": 1,
        "estimated_calls": 1 if delta.get("estimated") else 0,
    }
    _fold(job_id, fields)


def note_tool(name: str, args: dict[str, Any], result_bytes: int,
              outcome: str) -> None:
    """Attribute one tool call and its result size to the current job.

    The parent's report-read bytes are tracked separately: when the main
    thread reads a path under an agent-report directory, that is the exact
    point where delegated exploration re-enters the main context.
    """
    job_id = current_job()
    if job_id:
        _fold(job_id, {
            "tool_calls": 1,
            "tool_errors": 0 if outcome == "ok" else 1,
            "tool_result_bytes": max(0, int(result_bytes)),
        })
        return
    if name == "read_file":
        paths = args.get("path") if isinstance(args, dict) else None
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list):
            return
        try:
            from ._subagent import _agents_report_dir
            report_dir = _agents_report_dir()
        except Exception:
            return
        for p in paths:
            if isinstance(p, str) and p.startswith(report_dir + "/"):
                _fold("__parent__", {"report_read_bytes": max(0, int(result_bytes))})
                break


def note_report(job_id: str, nbytes: int) -> None:
    if not job_id:
        return
    _fold(job_id, {"report_bytes": max(0, int(nbytes))})


def note_injected(job_id: str, nbytes: int) -> None:
    """Bytes of this job's answer actually placed in the parent transcript."""
    if not job_id:
        return
    _fold(job_id, {"injected_bytes": max(0, int(nbytes))})


def get(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        rec = _JOBS.get(job_id)
        return dict(rec) if rec is not None else None


def snapshot() -> list[dict[str, Any]]:
    with _LOCK:
        return [dict(v) for v in _JOBS.values()]


def reset() -> None:
    """Test/session teardown: clear the registry and this thread's binding."""
    with _LOCK:
        _JOBS.clear()
    _CURRENT.__dict__.clear()


def _reset_for_tests() -> None:
    reset()