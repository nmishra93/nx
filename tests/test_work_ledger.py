"""Working-state ledger (0.188.0): pre-final feedback, digest block, live guards."""
import json

from nx import _work_ledger as wl


def _call(i, name, **a):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": f"c{i}", "function": {"name": name, "arguments": json.dumps(a)}}]}


def _res(i, text="ok"):
    return {"role": "tool", "tool_call_id": f"c{i}", "content": text}


U = {"role": "user", "content": "fix the bug"}


def test_edit_without_check_nudges_once():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1)]
    note = wl.pre_final_note(msgs)
    assert note and "a.py" in note and "ran nothing" in note
    msgs.append({"role": "user", "content": wl.final_note_message(note)})
    # model re-answers without checking: a second reminder is allowed once, then silent
    assert wl.pre_final_note(msgs)
    msgs.append({"role": "user", "content": wl.final_note_message(note)})
    assert wl.pre_final_note(msgs) is None


def test_check_after_edit_is_clean():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1),
            _call(2, "run_bash", command="pytest -q"), _res(2, "3 passed\n[exit: 0]")]
    assert wl.pre_final_note(msgs) is None


def test_inspection_is_not_a_check():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1),
            _call(2, "run_bash", command="git diff"), _res(2, "x\n[exit: 0]")]
    assert wl.pre_final_note(msgs)


def test_failing_last_check_flagged():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1),
            _call(2, "run_bash", command="pytest"), _res(2, "1 failed\n[exit: 1]")]
    note = wl.pre_final_note(msgs)
    assert note and "exited 1" in note


def test_read_only_turn_never_nudged():
    msgs = [U, _call(1, "read_file", path="a.py"), _res(1)]
    assert wl.pre_final_note(msgs) is None


def test_prior_turn_edits_do_not_count():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1),
            {"role": "user", "content": "thanks, what does b do?"}]
    assert wl.pre_final_note(msgs) is None


def test_open_todos_flagged():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1),
            _call(2, "run_bash", command="pytest"), _res(2, "ok\n[exit: 0]"),
            _call(3, "todo_write", todos=[{"text": "docs", "status": "pending"}]), _res(3)]
    note = wl.pre_final_note(msgs)
    assert note and "todo" in note


def test_failed_edit_not_counted():
    msgs = [U, _call(1, "edit_file", path="a.py"), _res(1, "ERROR: no match")]
    assert wl.pre_final_note(msgs) is None


def test_env_off(monkeypatch):
    monkeypatch.setenv("NX_WORK_LEDGER", "0")
    assert wl.pre_final_note([U, _call(1, "edit_file", path="a.py"), _res(1)]) is None
    assert wl.work_ledger_block([U]) == ""


def test_digest_block():
    head = [U, _call(1, "edit_file", path="a.py"), _res(1), _call(2, "edit_file", path="a.py"), _res(2),
            _call(3, "run_bash", command="pytest -q"), _res(3, "boom\n[exit: 2]")]
    b = wl.work_ledger_block(head)
    assert b.startswith("--- WORK LOG") and "a.py×2" in b and "exit 2" in b
    assert wl.work_ledger_block([U]) == ""


def test_memory_write_speed_bump_once():
    wl.reset()
    assert "NOT WRITTEN" in wl.pre_call("memory_write", {})
    assert wl.pre_call("memory_write", {}) is None
    wl.reset()
    wl.note_result("memory_search", {}, "x")
    assert wl.pre_call("memory_write", {}) is None
    wl.reset()


def _long(n_pairs, **kw):
    msgs = [{"role": "user", "content": "update every config"}]
    for i in range(1, n_pairs + 1):
        msgs += [_call(i, "edit_file", path=f"f{i}.py"), _res(i)]
    return msgs


def test_state_card_fires_after_long_stretch_once():
    msgs = _long(13)
    card = wl.state_card(msgs)
    assert card and "update every config" in card and "f1.py" in card and "no check since" in card
    msgs.append({"role": "user", "content": card})
    assert wl.state_card(msgs) is None          # just issued
    msgs += _long(13)[1:]
    assert wl.state_card(msgs)                  # fires again after another stretch


def test_state_card_quiet_when_short_or_stateless(monkeypatch):
    assert wl.state_card(_long(3)) is None
    reads = [U] + [x for i in range(1, 20) for x in (_call(i, "read_file", path="a"), _res(i))]
    assert wl.state_card(reads) is None         # nothing to report
    monkeypatch.setenv("NX_STATE_CARD", "0")
    assert wl.state_card(_long(13)) is None
