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
