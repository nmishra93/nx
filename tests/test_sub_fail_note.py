"""NX_SUB_FAIL_NOTE: flag-gated pre-finish guard for failed sub-agents.

Follows tests/test_subagent_tier2_help.py style — drive the SHIPPED decision
helper (nx._work_ledger._sub_fail_note) and the registry append
(nx._subagent._record_sub_outcome); do not re-implement the gate here.
"""
from __future__ import annotations

import threading


from nx import _subagent
from nx import _work_ledger as wl


def _failed(job: str = "job-1") -> dict:
    return {"job_id": job, "failed": True, "reason": "cap", "acked": False}


_EDIT_FAIL_MSGS = [
    {"role": "user", "content": "do the thing"},
    {"role": "assistant", "content": "running the checks first", "tool_calls": [
        {"id": "c1", "function": {"name": "run_bash",
                                  "arguments": {"command": "pytest -q"}}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "3 failed\n[exit 1]"},
    {"role": "assistant", "content": "editing anyway", "tool_calls": [
        {"id": "c2", "function": {"name": "edit_file",
                                  "arguments": {"path": "nx/foo.py"}}}]},
    {"role": "tool", "tool_call_id": "c2", "content": "ok"},
    {"role": "assistant", "content": "tracking the rest", "tool_calls": [
        {"id": "c3", "function": {"name": "todo_write",
                                  "arguments": {"todos": [
                                      {"text": "write the thing",
                                       "status": "in_progress"}]}}}]},
    {"role": "tool", "tool_call_id": "c3", "content": "ok"},
]

# golden body: exact _pre_final_core wording for edit + failing check + open todo
_GOLDEN = ("before you finish: you edited nx/foo.py after your last "
           "check — run the project's own test/lint/run command now (or the "
           "file itself), or say plainly that you could not verify. your todo "
           "list still has 1 unfinished item(s) (write the thing) — finish them "
           "or mark them done/dropped honestly. Then give your final answer.")


def test_flag_off_golden_note(monkeypatch):
    """Flag off + ledger on: pre_final_note is EXACTLY the ledger body."""
    monkeypatch.delenv("NX_SUB_FAIL_NOTE", raising=False)
    monkeypatch.delenv("NX_WORK_LEDGER", raising=False)
    assert wl.pre_final_note(_EDIT_FAIL_MSGS) == _GOLDEN


def test_flag_on_rides_pre_final_note(monkeypatch):
    """Flag on: the failed-sub line is appended through pre_final_note itself."""
    from nx import _state as st
    monkeypatch.setenv("NX_SUB_FAIL_NOTE", "1")
    monkeypatch.delenv("NX_WORK_LEDGER", raising=False)
    st._SUB_OUTCOMES.append(dict(_failed("job-77")))
    note = wl.pre_final_note(_EDIT_FAIL_MSGS)
    assert note.startswith(_GOLDEN)
    assert "1 sub-agent(s) ended failed/cap/partial (job ids job-77)" in note


def test_flag_on_works_with_ledger_off(monkeypatch):
    """NX_SUB_FAIL_NOTE=1 + NX_WORK_LEDGER=0: the guard still fires (fix 3)."""
    from nx import _state as st
    monkeypatch.setenv("NX_SUB_FAIL_NOTE", "1")
    monkeypatch.setenv("NX_WORK_LEDGER", "0")
    st._SUB_OUTCOMES.append(dict(_failed("job-88")))
    note = wl.pre_final_note(_EDIT_FAIL_MSGS)
    assert note is not None
    assert note.startswith("1 sub-agent(s) ended failed/cap/partial")
    assert "job-88" in note


def test_flag_on_fires_once(monkeypatch):
    reg = [_failed()]
    monkeypatch.setenv("NX_SUB_FAIL_NOTE", "1")
    note = wl._sub_fail_note(reg, "Everything is complete.")
    assert note and "1 sub-agent(s) ended failed/cap/partial" in note
    assert "job-1" in note
    # acked -> second pass never nags
    assert wl._sub_fail_note(reg, "Everything is complete.") is None


def test_draft_acknowledges_failure(monkeypatch):
    monkeypatch.setenv("NX_SUB_FAIL_NOTE", "1")
    reg = [_failed()]
    for draft in ("The sub-agent was capped at its turn budget.",
                  "The job failed on part A.",
                  "That sub-agent hit an error mid-run.",
                  "The sub-agent left the migration unverified.",
                  "Part of the job is incomplete."):
        assert wl._sub_fail_note([dict(_failed())], draft) is None
    # tightened guard (fix 4): a bare failure word with NO sub/job reference
    # nearby no longer silences the guard
    for draft in ("The agent failed on part A.",
                  "Partially done — the rest is unverified.",
                  "I could not run the checks.",
                  "The run hit an error.",
                  "Everything is complete."):
        assert wl._sub_fail_note([dict(_failed())], draft) is not None


def test_clean_done_subs_no_fire(monkeypatch):
    monkeypatch.setenv("NX_SUB_FAIL_NOTE", "1")
    reg = [{"job_id": "job-1", "failed": False, "reason": None, "acked": False},
           {"job_id": "job-2", "failed": True, "reason": "cap", "acked": True}]
    assert wl._sub_fail_note(reg, "All good.") is None


def test_flag_off_no_ack_needed(monkeypatch):
    """With the flag off, _sub_fail_note is not even consulted (gate in the
    call site) — drive the reader seam directly."""
    monkeypatch.delenv("NX_SUB_FAIL_NOTE", raising=False)
    assert not wl.sub_fail_enabled()


def test_record_sub_outcome_appends(monkeypatch):
    reg: list = []
    monkeypatch.setattr(_subagent, "_answer_completion", lambda a: "partial")
    _subagent._record_sub_outcome("job-9", "partial", "[sub-agent stopped early ...]")
    from nx import _state as st
    reg = st._SUB_OUTCOMES
    assert reg[-1] == {"job_id": "job-9", "failed": True,
                       "reason": "cap", "acked": False}


def test_record_sub_outcome_clean_done():
    _subagent._record_sub_outcome("job-10", "done", "RESULT\nok")
    from nx import _state as st
    e = st._SUB_OUTCOMES[-1]
    assert e["failed"] is False and e["reason"] is None


def test_registry_thread_safety():
    from nx import _state as st
    reg = st._SUB_OUTCOMES
    before = len(reg)
    def worker(i: int) -> None:
        _subagent._record_sub_outcome(f"t-{i}", "error", "ERROR: boom")
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    new = reg[before:]
    assert len(new) == 16
    assert all(e["failed"] and e["reason"] == "error" for e in new)
