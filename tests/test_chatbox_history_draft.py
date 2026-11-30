#!/usr/bin/env python3
"""Up/Down history recall must not destroy a half-typed prompt.

Regression for the lost-draft bug: typing something, mis-pressing Up (which
loads the previous submission), then pressing Down used to paint an empty
line over the draft, losing it with no way back. readline/bash stash the
draft at the bottom of the history and hand it back on the way down; these
tests pin that behavior through the real key loop.
"""
import contextlib
import os
import sys
import tempfile

_tmp = tempfile.mkdtemp(prefix="nx-chatbox-draft-")
os.environ["NX_ENV_FILE"] = "/dev/null"
os.environ["NX_SESSIONS_DIR"] = _tmp
os.environ["NX_HOME"] = _tmp

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from nx import _chatbox  # noqa: E402

HISTORY = ["first older message", "second older message"]


class _Output:
    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        pass


class _Input:
    def __init__(self, fd: int):
        self._fd = fd

    def fileno(self) -> int:
        return self._fd


class _Keys:
    """Scripted stdin for the editor loop.

    Keys are given whole ("a", "\r", "\x1b[A"); the loop reads an escape as
    `\\x1b` from `_raw_read_key` then drains the tail with
    `_raw_read_available`, so a whole escape is split across the two.
    """

    def __init__(self, keys: list[str]):
        self._keys = list(keys)
        self._tail: str | None = None

    def key(self, _fd: int) -> str:
        k = self._keys.pop(0)
        if k.startswith("\x1b") and len(k) > 1:
            self._tail = k[1:]
            return "\x1b"
        self._tail = None
        return k

    def available(self, _fd: int, timeout: float = 0.0) -> str:
        tail, self._tail = self._tail, None
        if tail is None:
            raise AssertionError("_raw_read_available called with no pending tail")
        return tail


def _run(monkeypatch, keys: list[str], history: list[str] | None = None) -> str:
    read_fd, write_fd = os.pipe()
    feed = _Keys(keys)
    monkeypatch.setattr(_chatbox.sys, "stdin", _Input(read_fd))
    monkeypatch.setattr(_chatbox.sys, "stdout", _Output())
    monkeypatch.setattr(_chatbox, "raw_mode",
                        lambda *_a, **_kw: contextlib.nullcontext())
    monkeypatch.setattr(_chatbox, "term_width", lambda: 80)
    monkeypatch.setattr(_chatbox, "wait_ready", lambda *_a: True)
    monkeypatch.setattr(_chatbox, "_raw_read_key", feed.key)
    monkeypatch.setattr(_chatbox, "_raw_read_available", feed.available)
    try:
        return _chatbox._chatbox_raw(history=list(history) if history else [])
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _type(text: str) -> list[str]:
    return list(text)


def test_up_then_down_restores_the_draft(monkeypatch):
    """The reported bug: Up by mistake, Down, and the draft is back."""
    keys = _type("fix the failing test") + ["\x1b[A", "\x1b[B", "\r"]
    assert _run(monkeypatch, keys, HISTORY) == "fix the failing test"


def test_history_recall_still_works(monkeypatch):
    """Guard the behavior the fix must not break: Up loads the entry, Enter
    submits it."""
    keys = ["\x1b[A", "\r"]
    assert _run(monkeypatch, keys, HISTORY) == "second older message"


def test_down_walks_entries_then_returns_the_draft(monkeypatch):
    """Up, Up into the history, Down, Down back out to the typed line."""
    keys = _type("keep typing this") + ["\x1b[A", "\x1b[A", "\x1b[B", "\x1b[B", "\r"]
    assert _run(monkeypatch, keys, HISTORY) == "keep typing this"
    # The mid-history Down landed on the newest entry, not straight on the draft.
    assert _run(monkeypatch, _type("x") + ["\x1b[A", "\x1b[A", "\x1b[B", "\r"],
                                          HISTORY) == "second older message"


def test_draft_restashes_after_typing_again(monkeypatch):
    """Up, Down, keep typing, Up, Down → the *latest* draft, not the text
    stashed by the first Up."""
    keys = (_type("draft typed") + ["\x1b[A", "\x1b[B"] + _type(" more")
            + ["\x1b[A", "\x1b[B", "\r"])
    assert _run(monkeypatch, keys, HISTORY) == "draft typed more"


def test_up_from_a_history_entry_walks_back_to_the_draft(monkeypatch):
    """Mid-history Down advances one entry at a time; one past the newest is
    the draft, never an empty line."""
    keys = _type("draft") + ["\x1b[A", "\x1b[A", "\x1b[B", "\x1b[B", "\x1b[B", "\r"]
    assert _run(monkeypatch, keys, HISTORY) == "draft"


def test_down_with_empty_history_is_a_no_op(monkeypatch):
    """No recall entries yet: Down must not invent a frame or eat the line."""
    keys = _type("still here") + ["\x1b[B", "\r"]
    assert _run(monkeypatch, keys, []) == "still here"
