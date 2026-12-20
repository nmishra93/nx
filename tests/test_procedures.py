"""Workspace procedure rules (0.189.0): speed bump, final gaps, plan seeding."""
import json

import pytest

from nx import _procedures as pr
from nx import _state as st
from nx import _work_ledger as wl

RULES = {"rules": [
    {"id": "dedupe", "when": {"tool": "run_bash", "match": r"\bsunk\s+submit\b"},
     "needs": {"match": r"\bsunk\s+campaigns\b"}, "say": "Dedupe first.", "todo": "Dedupe against finished"},
    {"id": "brief", "when": {"tool": "read_file", "match": "HANDOFF_"},
     "needs": {"match": r"handoffs\.py\s+brief"}, "say": "Use brief first."},
    {"id": "consumers", "final": True, "request": "delet|remov", "needs": {"match": "grep|registry"},
     "say": "Look for consumers before refusing."},
]}


@pytest.fixture(autouse=True)
def _rules(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text(json.dumps(RULES))
    monkeypatch.setenv("NX_PROCEDURES", str(f))
    monkeypatch.setenv("NX_TODO_FILE", "")
    monkeypatch.setattr(st, "_TODOS", [], raising=False)
    wl.reset()
    pr._CACHE.clear()
    yield
    wl.reset()


def _call(i, name, **a):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": f"c{i}", "function": {"name": name, "arguments": json.dumps(a)}}]}


def _res(i, t="ok"):
    return {"role": "tool", "tool_call_id": f"c{i}", "content": t}


def U(t="go"):
    return {"role": "user", "content": t}


def test_bump_once_then_passes():
    sub = {"command": "sunk submit --antigen X"}
    msgs = [U(), _call(1, "run_bash", **sub)]
    pr.bind(msgs)
    out = pr.check_call("run_bash", sub)
    assert out and out.startswith("NOT RUN (procedure `dedupe`)")
    assert pr.check_call("run_bash", sub) is None  # retry goes through


def test_needs_met_earlier_or_chained():
    sub = {"command": "sunk submit x"}
    msgs = [U(), _call(1, "run_bash", command="sunk campaigns"), _res(1), _call(2, "run_bash", **sub)]
    pr.bind(msgs)
    assert pr.check_call("run_bash", sub) is None
    wl.reset()
    chained = {"command": "sunk campaigns && sunk submit x"}
    pr.bind([U(), _call(1, "run_bash", **chained)])
    assert pr.check_call("run_bash", chained) is None


def test_turn_scope_ignores_previous_turn():
    sub = {"command": "sunk submit x"}
    msgs = [U("a"), _call(1, "run_bash", command="sunk campaigns"), _res(1), U("b"), _call(2, "run_bash", **sub)]
    pr.bind(msgs)
    assert pr.check_call("run_bash", sub)


def test_other_tool_and_no_match_untouched():
    pr.bind([U(), _call(1, "read_file", path="a.py")])
    assert pr.check_call("read_file", {"path": "a.py"}) is None
    pr.bind([U(), _call(1, "read_file", path="handoffs/HANDOFF_x.md")])
    assert "brief" in pr.check_call("read_file", {"path": "handoffs/HANDOFF_x.md"})


def test_final_gap_for_request_and_skipped_step():
    msgs = [U("please delete lake/x.parquet"), _call(1, "run_bash", command="ls")]
    assert any("consumers" in g for g in pr.final_gaps(msgs))
    ok = [U("please delete lake/x.parquet"), _call(1, "run_bash", command="grep -rn x .")]
    assert not pr.final_gaps(ok)
    skipped = [U("go"), _call(1, "run_bash", command="sunk submit x")]
    assert any("dedupe" in g for g in pr.final_gaps(skipped))
    tagged = skipped + [{"role": "user", "content": "[Runtime note: before you finish: (procedure dedupe) x]"}]
    assert not pr.final_gaps(tagged)


def test_pre_final_note_uses_procedures_on_read_only_turn():
    msgs = [U("remove the file"), _call(1, "run_bash", command="ls")]
    note = wl.pre_final_note(msgs)
    assert note and "consumers" in note


def test_seed_plan_from_list_and_rule(monkeypatch):
    req = "do these:\n1. fix a\n2. fix b\n3. fix c"
    msgs = [U(req)]
    assert pr.seed_plan(msgs)
    assert [t["text"] for t in st._TODOS] == ["fix a", "fix b", "fix c"]
    assert msgs[-2]["tool_calls"][0]["function"]["name"] == "todo_write"
    assert not pr.seed_plan([U(req)])  # open plan: leave it alone
    st._TODOS = []
    m2 = [U("submit it, then check")]
    assert not pr.seed_plan(m2)  # no list, and no rule's request regex matches


def test_bad_or_missing_rules_are_noops(tmp_path, monkeypatch):
    f = tmp_path / "bad.json"
    f.write_text("{nope")
    monkeypatch.setenv("NX_PROCEDURES", str(f))
    pr._CACHE.clear()
    pr.bind([U(), _call(1, "run_bash", command="sunk submit")])
    assert pr.check_call("run_bash", {"command": "sunk submit"}) is None
    monkeypatch.setenv("NX_PROCEDURES", "0")
    assert pr.load_rules() == []


def test_rule_steps_alone_are_anchored_to_the_request(tmp_path, monkeypatch):
    f = tmp_path / "q.json"
    f.write_text(json.dumps({"rules": [{"id": "d", "request": "fold", "todo": "Dedupe first", "say": "x"}]}))
    monkeypatch.setenv("NX_PROCEDURES", str(f))
    pr._CACHE.clear()
    msgs = [U("fold A against B on sunk")]
    assert pr.seed_plan(msgs)
    texts = [t["text"] for t in st._TODOS]
    assert texts[0] == "Dedupe first" and texts[1].startswith("Do the requested work: fold A")
    assert texts[-1].startswith("Report")
