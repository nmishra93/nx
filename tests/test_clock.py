import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nx import _clock
from nx._runtime_notes import RUNTIME_NOTE_PREFIX, _is_runtime_note


def test_now_line_has_weekday_date_tz(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    import time
    time.tzset()
    assert _clock.now_line(1766223660.0) == "Current date/time: Saturday 2025-12-20 09:41 UTC (UTC+00:00)"


def test_gap_note_only_when_stale_and_append_only(monkeypatch):
    monkeypatch.delenv("NX_CLOCK", raising=False)
    _clock._last_stamp = 1000.0
    msgs = [{"role": "user", "content": "hi"}]
    assert not _clock.maybe_gap_note(msgs, now=1000.0 + 29 * 60)
    assert msgs == [{"role": "user", "content": "hi"}]
    assert _clock.maybe_gap_note(msgs, now=1000.0 + 31 * 60)
    assert len(msgs) == 2 and _is_runtime_note(msgs[1]) and msgs[1]["content"].startswith(RUNTIME_NOTE_PREFIX)
    # stamp refreshed: an immediate follow-up adds nothing
    assert not _clock.maybe_gap_note(msgs, now=1000.0 + 32 * 60)


def test_disabled(monkeypatch):
    monkeypatch.setenv("NX_CLOCK", "0")
    _clock._last_stamp = 0.0
    assert not _clock.maybe_gap_note([], now=10**9)
