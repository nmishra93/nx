"""Session-scoped registry of clobber targets THIS session was approved for.

The clobber guard (`_clobber.clobber_targets`) forces an approval prompt the
first time a run_bash command truncates an existing, non-empty file — even in
YOLO, because a truncated file is unrecoverable. But without memory of the
approval, the SAME file re-prompts on every later truncation of it in the
session (a model rewriting a probe file five times = five identical prompts).
The user's Y answered the question once; re-asking trains Y-mashing, which is
exactly what the guard's own docstring says a guard must not do.

This module records the approved targets so the guard can subtract them, the
same shape as `_stagedclaim` does for the git-index guard. In-process only,
deliberately: an approval is this session's consent, not a property of the
file. A path approved here keeps prompting for OTHER sessions — and nx's
staleness guard, /undo and the unified diff of the write tools are untouched.

One deliberate asymmetry with the write tools: the approval covers the file,
not the command — but since 0.183.0 it EXPIRES: a truncation re-prompts once
the file's mtime changes (its contents differ from what was approved), and
the claim is recorded against the file's (realpath, size, mtime) at approval
time. A file rewritten by anything else in between — a write tool, another
session, the model itself — is no longer covered, so the guard re-asks.
In-process only, deliberately: an approval is this session's consent, not a
property of the file. A path approved here keeps prompting for OTHER
sessions — and nx's staleness guard, /undo and the unified diff of the
write tools are untouched.
"""
from __future__ import annotations

import os
import threading
from collections.abc import Iterable

_LOCK = threading.Lock()
# (realpath, size, mtime_ns) of every clobber target this session's user
# already approved. Keyed on file state, not path alone, so the claim only
# covers the exact contents the user saw when answering Y — a rewrite by any
# other surface invalidates it and the guard re-prompts (0.183.0).
_APPROVED: set[tuple[str, int, int]] = set()


def _stat_key(path: str) -> tuple[str, int, int] | None:
    try:
        stt = os.stat(path)
    except OSError:
        return None
    return (os.path.realpath(path), stt.st_size, stt.st_mtime_ns)


def mark_clobbered(paths: Iterable[str]) -> None:
    """Record `paths` as clobber-approved for this session, keyed on the
    file's current (size, mtime) — best-effort: a path that can't be
    normalized is skipped, never raised into the caller."""
    keys: list[tuple[str, int, int]] = []
    for p in paths:
        if not p:
            continue
        key = _stat_key(p)
        if key is not None:
            keys.append(key)
    if keys:
        with _LOCK:
            _APPROVED.update(keys)


def approved_clobbers(paths: Iterable[str]) -> set[str]:
    """Which of `paths` this session already approved — only while the file
    still has the (size, mtime) it had when approved. The SAME strings it was
    given, so the caller can subtract them from its own list."""
    with _LOCK:
        approved = set(_APPROVED)
    out: set[str] = set()
    for p in paths:
        if not p:
            continue
        try:
            if _stat_key(p) in approved:
                out.add(p)
        except OSError:
            continue
    return out
