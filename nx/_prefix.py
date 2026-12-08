"""The canonical prompt-prefix block — the one place that decides what sits
between the `SYSTEM` message and the first real turn (PERF.md PF-15, invariant
I-4).

A fresh session and a resumed one used to assemble this head their own way, and
the split was user-visible in the *cache*, not just the transcript: a fresh
session got four notes (AGENTS.md, the memory index, orientation, delegation)
appended by `_dispatch._initial_messages`, a resumed one got only two of them
rebuilt from `_resume.resumed_messages`. Any difference in these leading bytes
is a server prompt-prefix cache miss for the *entire* prompt, every turn, and it
shows up only as a mysterious `cached: 0%`.

So the block has one producer (`prefix_notes`) used by both paths, and one
pinned copy per session (`pin_prefix` / `check_prefix`) so a future regression
is a visible warning instead of a silent `cached: 0%`. The pin is checked with
`model_turn`, i.e. immediately before a request is sent — the only place a
prefix mutation can actually cost anything.

Byte-stability rules for anything added here:
  • nothing date/branch/pid/flag-dependent may be interpolated (SYSTEM is a
    static literal for exactly this reason);
  • the block is prepended/kept at the head, never rewritten — a note that
    needs refreshing is APPENDED at the tail (see _memory_cmd._refresh_memory_note)
    so the bytes before the turn boundary never move.
"""
from __future__ import annotations

import json
from typing import Any, Optional, cast

import threading

from . import _state as st
# Pure-constants module (no imports of its own), so this cannot cycle even
# though _prefix sits on the earliest import path in the package.
from ._prompts import DIGEST_DELEGATION_LOG_HEADER, DIGEST_USER_LOG_HEADER

# The headers every prefix note opens with. Used to recognise the block inside a
# live message list (the notes are ordinary user-role messages, so role alone
# cannot identify them) — keep these in sync with the producers in
# prefix_notes(); a note whose header is missing here is simply not pinned.
PREFIX_MARKERS = (
    "[Project instructions from AGENTS.md",
    "[Saved memories",
    "[Orientation note:",
    "[Delegation note:",
    # 0.171.0: the web_fetch session-start note (static text, NX_WEBFETCH gate).
    "[Web note:",
    # 0.162.0 (PTC Phase 2): the run_tools session-start note (static text;
    # the dynamic stub source rides the runtime-note tail, never the prefix).
    "[PTC note:",
)

# This session's pinned head: the JSON of SYSTEM followed by the prefix notes as
# they stood when the session started. None = nothing pinned (e.g. a sub-agent
# turn whose messages do not begin with the session SYSTEM, or a test that never
# called pin_prefix). Used to be one plain module global — concurrent turn loops
# in one process (parallel batch, async fan-out) clobbered each other's pin, so
# check_prefix warned spuriously and re-pinned to the wrong head (swarm audit
# P2). Now: a per-thread pin lives on _PREFIX_TLS while a loop holds it (see
# _prefix_pin_ctx); the module global remains the default store outside that —
# tests, import time, and every existing read keep working.
_PREFIX_TLS = threading.local()
pinned: Optional[list[str]] = None


def _get_pinned() -> Optional[list[str]]:
    v = getattr(_PREFIX_TLS, "pinned", _PREFIX_TLS)
    if v is not _PREFIX_TLS:
        return cast("Optional[list[str]]", v)
    return pinned


def _set_pinned(v: Optional[list[str]]) -> None:
    _PREFIX_TLS.pinned = v


class _prefix_pin_ctx:
    """Scope a per-thread pin: entered by a turn loop that pinned its own head
    (pin_prefix), left in place on exit (re-pin-to-global never happens — the
    module-global pin is only ever written by the outermost, single-session
    driver, exactly as pre-swarm)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        _set_pinned(None)
        return False


def is_prefix_note(msg: Any) -> bool:
    """True when *msg* is one of the session-start prefix notes."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    return isinstance(content, str) and content.lstrip().startswith(PREFIX_MARKERS)


# Every OTHER `[...]`-bracketed block nx injects into the transcript as an
# ordinary user-role message — i.e. text that is the HARNESS talking, not the
# user or the model. The injected-block census, each marker with its producer:
#   [Runtime note:            nx/_runtime_notes.py:24 RUNTIME_NOTE_PREFIX — the
#                             one-time injection contract (recovery nudges,
#                             backgrounded-job guidance, async sub-agent
#                             answers, verify results). Also the wrap-up /
#                             reasoning-stall / malformed-call notes built in
#                             nx/_turn.py:392,417 and nx/_turn_toolcalls.py:363.
#   [Steering note:           nx/_surfaces.py:125 STEER_WRAP (mid-turn user
#                             redirect) and the write-churn nudges in
#                             nx/_subagent.py:1375/1384.
#   [Plan mode active         nx/_plan.py:369 block, appended at nx/_plan.py:380.
#   [User pressed Esc         nx/_turn.py:771 and nx/_turn_toolcalls.py:312.
#   [User hard-cancelled      nx/_turn.py:781 and nx/_turn_toolcalls.py:323.
#   [User interrupted         nx/_turn.py:781 (Esc mid-stream).
#   [Auto-continuation:       nx/_autowake.py:76/89/114 (WAKE_INSTRUCTION,
#                             CAMPAIGN_WAKE_INSTRUCTION, STALL_WAKE_INSTRUCTION),
#                             appended as a user turn at nx/_repl.py:529 and
#                             nx/_batch.py:824. A wake is the harness resuming
#                             its own plan, not the user speaking: it must not
#                             count as a user turn, reach /memory save, get
#                             indexed into the FTS body, or land in the
#                             compress digest's USER TURN LOG (0.176.0). Adding
#                             it here fixes all four at once; no wake/streak
#                             logic reads this predicate, so the wake loop
#                             itself is unaffected.
# The prefix notes above (PREFIX_MARKERS) cover the AGENTS.md note
# (nx/_agents.py:42), the memory index note (nx/_memory_note.py:31/135-140,
# including the MEMORY_NOTE_CLEARED variant at :36-38), the orientation note
# (nx/_orientation.py:51), the delegation note (nx/_delegation_note.py:108),
# the web note (nx/_webnote.py:32) and the PTC note (nx/_ptc_exec.py).
#
# Deliberately an explicit marker list, NOT "starts with `[`": a genuine user
# message may well open with a bracketed path or tag (`[bug] the parser…`),
# and that blunt heuristic has exactly that bug at nx/_sessions_fs.py:1170-1175
# (user-turn counting via `not content.lstrip().startswith("[")`). Keep this
# list in sync with its producers the way PREFIX_MARKERS is.
SATELLITE_MARKERS = (
    "[Runtime note: ",
    "[Steering note:",
    "[Plan mode active",
    "[User pressed Esc",
    "[User hard-cancelled",
    "[User interrupted",
    "[Auto-continuation:",
)

# Opening marker of a text-protocol tool-result block (see
# is_observation_message). Producers: nx/_turn_toolcalls.py:452/462/464/475/479/
# 483; the trace reader re-derives its own per-tool variant (nx/_cli.py:326).
OBSERVATION_MARKER = "Observation ("

# Opening markers of the harness-written blocks that ride in the transcript as
# ordinary user-role messages but are MACHINERY, not the human: the compression
# digest turn itself (nx/_compress.compress, header pinned by
# _compress._SUMMARY_HEADER_RE and _sessions_fs's copy) and the two verbatim
# blocks the harness appends inside it — the human-turn log (0.176.0) and the
# delegated-work ledger (0.180.0, nx/_delegation_ledger).
#
# Why a THIRD list instead of entries in SATELLITE_MARKERS: these blocks are
# digest material that must stay searchable and must stay in the /memory save
# transcript, exactly like an `Observation (…)` block — `is_satellite_message`
# consumers EXCLUDE what they match, so folding them in there would drop the
# digest from FTS search and from the memory distiller. What they must never do
# is read as a human turn: a digest that is not at body[0] (a resumed or merged
# session can carry one mid-transcript, and the overflow tiers fold old digests)
# would otherwise be listed in the next fold's USER TURN LOG as something the
# user said — with the entire ledger and turn log quoted inside it. Same
# distinction _prefix already draws for observations; the census for
# `is_machine_user_message` is therefore SATELLITE_MARKERS ∪ OBSERVATION_MARKER
# ∪ these.
MACHINE_LOG_MARKERS = (
    "[Compressed context — ",
    DIGEST_USER_LOG_HEADER,
    DIGEST_DELEGATION_LOG_HEADER,
)


def is_satellite_message(msg: Any) -> bool:
    """True when *msg* is one of nx's own injected (satellite) blocks rather
    than a real user or model message.

    The one shared predicate for "this text is the harness talking", used by
    every distiller and every FTS body builder: injected blocks are ordinary
    user-role messages, so role alone cannot identify them (nx/_prefix.py:36-38).
    Consumers EXCLUDE such blocks from what they index or summarize, never from
    the stored transcript itself — the stored message list stays a faithful
    record (resume / undo / compress read it, _compress/_resume rely on the
    prefix block being present).

    Covers PREFIX_MARKERS (via is_prefix_note) plus every other bracketed block
    in SATELLITE_MARKERS. A genuine user message that merely begins with `[` is
    NOT matched unless it opens with one of these exact markers.
    """
    if is_prefix_note(msg):
        return True
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    if not isinstance(content, str):
        return False
    # Imported lazily: this module sits on a very early import path (_turn
    # imports _prefix), so it must not drag the note machinery in at module
    # scope. Same discipline as prefix_notes() below.
    from ._runtime_notes import RUNTIME_NOTE_PREFIX
    return content.lstrip().startswith((RUNTIME_NOTE_PREFIX, *SATELLITE_MARKERS))


def is_observation_message(msg: Any) -> bool:
    """True when *msg* is a text-protocol tool result (0.178.0).

    Under the text-protocol dialect there is no `role: "tool"`, so each turn's
    results are appended as ONE user-role message of `Observation (name):\n…`
    blocks joined by newlines (nx/_turn_toolcalls.py:452/475, parsed back out by
    nx/_cli.py:326). The results themselves are multi-line, so only the FIRST
    line carries a marker — hence the prefix test on the whole content.

    Deliberately NOT part of `is_satellite_message`: an observation is a tool
    result, i.e. real session material, and in native mode the same content is
    `role: "tool"`, which every distiller and the FTS body KEEP. Folding it in
    would make text-protocol sessions lose their tool results from search and
    from `/memory save` while native sessions kept them — a protocol-dependent
    divergence, not a fix. Use `is_machine_user_message` for the question it
    actually answers: "did the human type this?"

    Same residual false positive as the satellite markers: a human turn that
    literally opens with `Observation (` counts. Consistent with the explicit-
    marker-list rule above (never `startswith("[")`).
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    return isinstance(content, str) and content.lstrip().startswith(OBSERVATION_MARKER)


def is_machine_log_block(msg: Any) -> bool:
    """True when *msg* is a harness-written digest block (0.180.0): a
    compression digest turn, or a USER TURN LOG / DELEGATED WORK LOG header
    riding in a user-role message.

    These are machinery the human never typed, but they are NOT satellites —
    they must stay searchable and stay in the /memory transcript, like an
    `Observation (…)`. They are excluded from "did the human type this?" only
    (see MACHINE_LOG_MARKERS for why a third list rather than SATELLITE_MARKERS
    entries)."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    return isinstance(content, str) and content.lstrip().startswith(MACHINE_LOG_MARKERS)


def is_machine_user_message(msg: Any) -> bool:
    """True when *msg* is a user-role message the human did NOT type (0.178.0).

    The union of `is_satellite_message` (the harness talking to the model),
    `is_observation_message` (a tool result standing in for `role: "tool"`) and
    `is_machine_log_block` (a digest turn or one of the harness-written verbatim
    blocks appended inside it, 0.180.0).
    Use it wherever code asks "is this a real user turn?" — counting user turns,
    taking the session's last request, listing the human's turns for a digest.
    Those sites tested role alone, so any injected machinery read as the user's
    own demand; under the text protocol the misattribution was severe, because
    EVERY tool turn lands as a user-role message.

    Not for distillers or index builders — those want `is_satellite_message`, so
    tool results stay searchable (see `is_observation_message`).
    """
    return (is_satellite_message(msg) or is_observation_message(msg)
            or is_machine_log_block(msg))


def prefix_notes() -> list[dict[str, Any]]:
    """The canonical, ordered prefix block: AGENTS.md, the memory index, the
    orientation note, the delegation note, the web note — each included only
    when its producer returns one. The single source of truth for both
    `_initial_messages()` and `_resume.resumed_messages()`.

    Producers are imported lazily: this module is imported by `_dispatch`, which
    in turn is imported early, and each producer pulls optional machinery
    (sub-agent config, memory store) that must not run at import time.
    """
    from ._ptc_exec import _load_ptc_note
    from ._agents import _load_agents_md_note
    from ._memory_cmd import _load_memory_note
    from ._orientation import _load_orientation_note
    from ._subagent import _load_delegation_note
    from ._webnote import _load_web_note

    root = getattr(st, "PROJECT_ROOT", None)
    candidates = (
        _load_agents_md_note(root),
        _load_memory_note(root),
        _load_orientation_note(),
        _load_delegation_note(),
        # 0.171.0: static web note, present only when web_fetch is offered
        # (NX_WEBFETCH != 0) — the delegation-note pattern.
        _load_web_note(),
        # 0.162.0 (PTC Phase 2): static PTC note, present only when run_tools
        # is offered (NX_PTC=1) — the delegation-note pattern. The stub-module
        # source itself is NOT here: it ships as a runtime-note tail
        # (_ptc_exec._stage_stub_source) so the pinned head bytes never move.
        _load_ptc_note(),
    )
    return [n for n in candidates if n is not None]


def _head_len(messages: list[dict[str, Any]]) -> int:
    """Length of the leading SYSTEM + prefix-note run in *messages*."""
    if not messages or not isinstance(messages[0], dict) \
            or messages[0].get("role") != "system":
        return 0
    i = 1
    while i < len(messages) and is_prefix_note(messages[i]):
        i += 1
    return i


def _encode(msgs: list[dict[str, Any]]) -> list[str]:
    return [json.dumps(m, sort_keys=True, ensure_ascii=False) for m in msgs]


def pin_prefix(messages: list[dict[str, Any]]) -> bool:
    """Record this session's prefix head (SYSTEM + notes) as the bytes every
    later request must still open with. Returns True when something was pinned.

    Only pins a genuine head: it refuses a list whose first message is not the
    session system prompt (a sub-agent transcript, a test fixture), so a check
    can never fire on a list this module was never asked to guard."""
    n = _head_len(messages)
    if n == 0:
        return False
    _set_pinned(_encode(messages[:n]))
    return True


def pinned_prefix() -> list[str]:
    """The pinned head as a copy (test/debug surface). [] when nothing pinned."""
    p = _get_pinned()
    return list(p) if p else []


def _same_session_head(messages: list[dict[str, Any]]) -> bool:
    """True if *messages* opens with the same SYSTEM bytes the pin recorded.

    This is the check-side twin of pin_prefix's refusal (line 105): a list
    whose first message is not the session system prompt — a sub-agent
    transcript, a test fixture — is not guardable, and checking it against the
    parent's pin would misfire (a sub-agent head is a *different* prompt by
    design, not a bust) and then re-pin the global to the sub-agent head,
    permanently destroying the signal."""
    if not messages or not isinstance(messages[0], dict) \
            or messages[0].get("role") != "system":
        return False
    pinned = _get_pinned()
    if pinned is None:
        return False
    return _encode([messages[0]])[0] == pinned[0]


def check_prefix(messages: list[dict[str, Any]], *, warn: bool = True) -> bool:
    """Verify *messages* still opens with the pinned bytes. Returns True when
    intact (or when nothing was pinned / the list is not guardable).

    A False means the prompt prefix moved: every earlier turn's bytes changed,
    so the server's prefix cache is busted for the rest of the session. This is
    exactly the failure PERF.md I-3/I-4 forbid (a mid-history rewrite or insert),
    and it is otherwise invisible — the turn simply costs more. Warns once to
    stderr unless *warn* is False (the test surface passes False)."""
    if _get_pinned() is None:
        return True
    if not _same_session_head(messages):
        return True  # not the session head (sub-agent turn, fixture): uncheckable
    cur = _get_pinned()
    if cur is None:
        return True
    head = _encode(messages[:len(cur)])
    if head == cur:
        return True
    if warn:
        if not _warned[0]:
            _warned[0] = True
            import sys
            print("[perf] prompt prefix changed mid-session — the server prefix "
                  "cache for the rest of this session is busted (PERF.md I-3/I-4)",
                  file=sys.stderr)
    # Re-pin: the damage is done, and re-warning every turn would be noise.
    pin_prefix(messages)
    return False


# Warn at most once per process — the first bust is the informative one.
_warned = [False]
