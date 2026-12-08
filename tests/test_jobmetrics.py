"""tests/test_jobmetrics.py — per-job orchestration telemetry (attribution ledger)."""
from __future__ import annotations

import threading

import pytest

from nx import _jobmetrics as jm


@pytest.fixture(autouse=True)
def _clean():
    jm.reset()
    yield
    jm.reset()


def test_note_model_attributes_to_bound_job():
    jm.start("job-1", tier="read", model="m")
    prev = jm.bind("job-1")
    try:
        jm.note_model({"input_tokens": 10, "output_tokens": 5,
                       "cache_read_tokens": 3, "reasoning_tokens": 2,
                       "estimated": 1})
        jm.note_model({"input_tokens": 1, "output_tokens": 1,
                       "cache_read_tokens": 0, "reasoning_tokens": 0})
    finally:
        jm.restore(prev)
    rec = jm.get("job-1")
    assert rec["input_tokens"] == 11
    assert rec["output_tokens"] == 6
    assert rec["cache_read_tokens"] == 3
    assert rec["reasoning_tokens"] == 2
    assert rec["api_calls"] == 2
    assert rec["estimated_calls"] == 1
    # unbound calls are not attributed anywhere
    jm.note_model({"input_tokens": 100, "output_tokens": 100})
    assert jm.get("job-1")["input_tokens"] == 11


def test_note_tool_attribution_and_report_reads():
    jm.start("job-1")
    prev = jm.bind("job-1")
    try:
        jm.note_tool("read_file", {"path": "/tmp/x"}, 42, "ok")
        jm.note_tool("grep", {"pattern": "x"}, 10, "error")
    finally:
        jm.restore(prev)
    rec = jm.get("job-1")
    assert rec["tool_calls"] == 2
    assert rec["tool_errors"] == 1
    assert rec["tool_result_bytes"] == 52


def test_report_read_bytes_only_when_unbound_and_under_report_dir(monkeypatch, tmp_path):
    from nx import _subagent as sa
    monkeypatch.setattr(sa, "_agents_report_dir", lambda: str(tmp_path))
    report = tmp_path / "job-9.md"
    report.write_bytes(b"x" * 77)
    jm.note_tool("read_file", {"path": str(report)}, 77, "ok")
    parent = jm.get("__parent__")
    assert parent is not None and parent["report_read_bytes"] == 77
    # a bound (child) read of the same path is a child tool call, not a parent read
    jm.start("job-1")
    prev = jm.bind("job-1")
    try:
        jm.note_tool("read_file", {"path": str(report)}, 77, "ok")
    finally:
        jm.restore(prev)
    assert jm.get("__parent__")["report_read_bytes"] == 77
    assert jm.get("job-1")["tool_calls"] == 1
    # path outside the report dir: nothing attributed
    jm.note_tool("read_file", {"path": "/etc/hostname"}, 5, "ok")
    assert jm.get("__parent__")["report_read_bytes"] == 77


def test_report_and_injected_bytes():
    jm.note_report("job-2", 500)
    jm.note_injected("job-2", 120)
    rec = jm.get("job-2")
    assert rec["report_bytes"] == 500
    assert rec["injected_bytes"] == 120
    jm.note_report("", 5)  # no-op, no crash
    jm.note_injected(None, 5)


def test_no_double_count_with_session_metrics(monkeypatch):
    """note_model/note_tool must never touch the session metrics module."""
    import nx._metrics as met
    calls = []
    monkeypatch.setattr(met, "_record_usage", lambda *a, **k: calls.append(a))
    jm.start("job-1")
    prev = jm.bind("job-1")
    try:
        jm.note_model({"input_tokens": 10, "output_tokens": 4})
        jm.note_tool("grep", {}, 5, "ok")
    finally:
        jm.restore(prev)
    assert calls == []  # attribution only


def test_finish_snapshot_and_idempotent_start():
    jm.start("job-3", tier="write")
    jm.start("job-3", tier="write")  # idempotent for a reused id
    prev = jm.bind("job-3")
    try:
        jm.note_tool("edit", {}, 10, "ok")
    finally:
        jm.restore(prev)
    snap = jm.finish("job-3", status="done", turns=4, elapsed_ms=12.5)
    assert snap["status"] == "done"
    assert snap["turns"] == 4
    assert snap["elapsed_ms"] == 12.5
    assert snap["tool_calls"] == 1
    assert jm.finish("missing") is None


def test_finish_killed_status_is_not_error():
    """0.181.1: a cooperatively killed agent finalizes its telemetry as
    "killed", not "error" — the exception path carries its true state."""
    jm.start("job-k", tier="read")
    assert jm.finish("job-k", status="killed", turns=2)["status"] == "killed"


def test_finish_prunes_oldest_finished_entries():
    """0.181.2: the registry is bounded — finished entries oldest-first are
    dropped past MAX_FINISHED_JOBS, running entries and __parent__ survive."""
    jm.MAX_FINISHED_JOBS = 3
    for i in range(5):
        jm.start(f"job-{i}")
        jm.finish(f"job-{i}", status="done", turns=1)
    assert jm.get("job-0") is None and jm.get("job-1") is None
    assert jm.get("job-2") is not None and jm.get("job-4") is not None
    # __parent__ never prunes
    jm._fold("__parent__", {"report_read_bytes": 10})
    jm.start("job-9")
    jm.finish("job-9", status="done")
    assert jm.get("__parent__") is not None
    # a still-running entry keeps its counters
    jm.start("job-live")
    jm.start("job-10")
    jm.finish("job-10", status="done")
    assert jm.get("job-live") is not None


def test_thread_isolation():
    jm.start("main-job")
    got = {}

    def worker():
        # a fresh thread sees no current job
        got["initial"] = jm.current_job()
        jm.note_model({"input_tokens": 7, "output_tokens": 1})
        jm.start("child-job")
        prev = jm.bind("child-job")
        try:
            jm.note_tool("grep", {}, 3, "ok")
        finally:
            jm.restore(prev)

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert got["initial"] is None
    # the other thread's notes never landed on this thread's job
    rec = jm.get("main-job")
    assert rec["input_tokens"] == 0 and rec["tool_calls"] == 0
    assert jm.get("child-job")["tool_calls"] == 1
    # this thread's binding is untouched
    assert jm.current_job() is None


def test_reset_clears_everything():
    jm.start("job-4")
    prev = jm.bind("job-4")
    jm.note_tool("ls", {}, 1, "ok")
    jm.restore(prev)
    jm.reset()
    assert jm.get("job-4") is None
    assert jm.snapshot() == []
    assert jm.current_job() is None
