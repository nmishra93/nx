"""Wall-clock awareness for the model (0.187.0).

The model has no clock: it guesses "today" from training data, which breaks
anything date-relative (handoff age, "last week's campaign", file mtimes,
dated filenames and commit/memory notes). Two cache-safe hooks:

  * `now_line()` — one line, folded into the session-start orientation note
    (paid once per session, inside the pinned prefix; minute resolution so a
    resumed session simply carries a fresh stamp).
  * `maybe_gap_note(messages)` — long sessions outlive the stamp (compaction +
    continuation keeps one session open for hours or days). When a new user
    message arrives >= NX_CLOCK_GAP_MIN minutes (default 30) after the last
    stamp, append ONE runtime note with the new time. Append-only, never a
    rewrite, so the server's prefix cache is untouched.

`NX_CLOCK=0` disables both.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from ._env import _env_int
from ._runtime_notes import RUNTIME_NOTE_PREFIX

_last_stamp: float | None = None


def _fmt(ts: float) -> str:
    d = datetime.fromtimestamp(ts).astimezone()
    off = d.strftime("%z")
    off = f"UTC{off[:3]}:{off[3:]}" if off else "UTC"
    return f"{d:%A %Y-%m-%d %H:%M} {d.tzname() or ''} ({off})".replace("  ", " ")


def enabled() -> bool:
    return _env_int("NX_CLOCK", 1) != 0


def now_line(now: float | None = None) -> str:
    """'Current date/time: Sunday 2026-12-20 09:41 PST (UTC-08:00)'. Records the stamp."""
    global _last_stamp
    now = time.time() if now is None else now
    _last_stamp = now
    return f"Current date/time: {_fmt(now)}"


def maybe_gap_note(messages: list[dict[str, Any]], now: float | None = None) -> bool:
    """Append a time runtime note when the last stamp is stale. True if appended."""
    global _last_stamp
    if not enabled():
        return False
    now = time.time() if now is None else now
    if _last_stamp is None:
        _last_stamp = now
        return False
    gap_min = (now - _last_stamp) / 60
    if gap_min < max(1, _env_int("NX_CLOCK_GAP_MIN", 30)):
        return False
    _last_stamp = now
    span = f"{gap_min / 60:.1f} h" if gap_min >= 90 else f"{int(gap_min)} min"
    messages.append({"role": "user", "content":
                     f"{RUNTIME_NOTE_PREFIX}time is now {_fmt(now)}; {span} since the last time check. "
                     "Re-verify anything time-sensitive (job status, file ages, deadlines).]"})
    return True
