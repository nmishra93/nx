import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nx as _nx
from nx import _batch


def test_named_session_in_store_is_continued(monkeypatch):
    saved = {"messages": [{"role": "system", "content": "old"}, {"role": "user", "content": "remember 48"},
                          {"role": "assistant", "content": "ok"}]}
    monkeypatch.setattr(_nx, "_load_session", lambda sid: saved if sid == "s1" else None)
    msgs = _batch._batch_start_messages({"session": "s1"}, "s1")
    texts = [m.get("content") for m in msgs]
    assert "remember 48" in texts and msgs[0]["role"] == "system" and msgs[0]["content"] == _nx.SYSTEM


def test_unnamed_or_missing_session_starts_fresh(monkeypatch):
    monkeypatch.setattr(_nx, "_load_session", lambda sid: {"messages": [{"role": "user", "content": "x"}]})
    assert "x" not in [m.get("content") for m in _batch._batch_start_messages({}, "auto-id")]
    monkeypatch.setattr(_nx, "_load_session", lambda sid: None)
    assert _batch._batch_start_messages({"session": "nope"}, "nope")[0]["role"] == "system"


def test_opt_out(monkeypatch):
    monkeypatch.setenv("NX_BATCH_RESUME", "0")
    monkeypatch.setattr(_nx, "_load_session", lambda sid: {"messages": [{"role": "user", "content": "remember 48"}]})
    assert "remember 48" not in [m.get("content") for m in _batch._batch_start_messages({"session": "s"}, "s")]


def test_task_start_index_survives_compaction():
    inst = {"role": "user", "content": "do it"}
    msgs = [{"role": "system", "content": "s"}] + [{"role": "user", "content": f"m{i}"} for i in range(5)] + [inst]
    assert _batch._task_start_index(msgs, inst, len(msgs)) == len(msgs)          # untouched list
    # fold: head replaced in place by one digest, instruction kept -> found by identity
    msgs[:] = [msgs[0], {"role": "user", "content": "[Compressed context — 6 earlier turns summarized; last 1 kept verbatim]\nx"}, inst, {"role": "assistant", "content": "ans"}]
    assert _batch._task_start_index(msgs, inst, 7) == 3
    assert msgs[3:][0]["content"] == "ans"
    # instruction itself folded away: start after the newest digest
    msgs[:] = [msgs[0], {"role": "user", "content": "[Compressed context — 9 earlier turns summarized; last 1 kept verbatim]\ny"}, {"role": "assistant", "content": "ans2"}]
    assert _batch._task_start_index(msgs, inst, 7) == 2
