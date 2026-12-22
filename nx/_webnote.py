"""Session-start web guidance: the note that steers the model toward web_fetch,
and its enable check.

Modeled on `_delegation_note.py` (same one-shot session-start user-role note +
marker-scan resume contract). Injected ONLY when the web_fetch schema is
actually offered (NX_WEBFETCH != 0) — see `_prefix.prefix_notes()`. The tool
description alone wasn't enough: models never reached for web_fetch unprompted
and answered current-versions/CVE/API-change questions straight out of training
data. A schema description reads as a *permission*, this reads as an
*expectation*, and it carries the trigger list. Kept out of the static SYSTEM
string so an offline session (NX_WEBFETCH=0) pays nothing for it."""
from __future__ import annotations

from ._env import _env_int

# Session-start web guidance, injected ONLY when the web_fetch schema is
# actually offered (NX_WEBFETCH != 0) — see _prefix.prefix_notes().
WEB_GUIDANCE = (
    "[Web note: the web_fetch tool is available this session — reach for it "
    "PROACTIVELY, without being asked, for anything where up-to-date "
    "information matters: current library versions, release notes/changelogs, "
    "recent CVEs, API changes, current best practices, an error message you "
    "don't recognize, or orienting in unfamiliar literature/docs/frameworks "
    "before coding. Even when confident, one quick web_fetch query for the "
    "latest docs is cheap insurance against stale training data. Local files "
    "first for project-local questions; web_fetch for the outside world.\n"
    "- With NX_SEARX_URL set (a self-hosted SearXNG) web search is markedly "
    "better — prefer it where available.]"
)

# Appended to WEB_GUIDANCE when sub-agents can actually browse (NX_SUBAGENTS=1
# and the sub-agent web gate on): the research-traffic rule. A literature sweep
# or deep-research request is N queries plus N page fetches, and every fetched
# page lands in the PARENT context and stays there for the rest of the session —
# the bloat the delegation note exists to prevent, for the web instead of the
# filesystem. Appended at note-build time (the WRITE_TIER_GUIDANCE pattern) so a
# no-sub-agents or no-web session never pays for a capability it does not have.
WEB_DELEGATION_GUIDANCE = (
    "\n- Multi-query web research — literature mining, a deep-research question, "
    "surveying several sources, a comparison across vendors or papers — goes to "
    "spawn_agent, NOT to your own web_fetch: fetched pages are large and would "
    "sit in this context for the rest of the session. Spawn one agent per "
    "independent thread with the question and why you need it, ask for findings "
    "plus source URLs, and keep only its report here. Independent threads go in "
    "ONE turn as separate calls so they run concurrently. Use your own web_fetch "
    "for the one-off lookup you need before your next decision."
)

# The marker _add_web_note_if_absent scans for (mirrors DELEGATION_NOTE_MARKER).
WEB_NOTE_MARKER = "[Web note:"


def _web_enabled() -> bool:
    """True when the web_fetch schema is being offered this session.
    Resolved through the top-level module attribute (WEBFETCH_ENABLED) so
    tests/REPL can flip it live; falls back to the env var."""
    import nx as _m
    try:
        return bool(_m.WEBFETCH_ENABLED)
    except AttributeError:
        return bool(_env_int("NX_WEBFETCH", 1))


def _delegate_web_research() -> bool:
    """True when web research can be handed off: the parent offers spawn_agent
    AND the sub-agent tiers would actually get web_fetch. Both read through the
    top-level module attributes (the live-attr convention, so tests flip
    behavior without a re-exec); imports stay lazy because _webnote is pulled in
    by _prefix early and the sub-agent config must not run at import time."""
    import nx as _m
    from ._env import _env_int
    try:
        subagents = bool(int(_m.NX_SUBAGENTS))
    except (AttributeError, TypeError, ValueError):
        subagents = bool(_env_int("NX_SUBAGENTS", 1))
    if not subagents:
        return False
    from ._subagent_tiers import _subagent_web_enabled
    return _subagent_web_enabled()


def _load_web_note() -> dict[str, str] | None:
    """User-role session-start note with the web triggers, or None when
    web_fetch is disabled this session (nothing to steer toward). Carries the
    research-delegation clause only when the hand-off target exists."""
    if not _web_enabled():
        return None
    text = WEB_GUIDANCE
    if _delegate_web_research():
        text += WEB_DELEGATION_GUIDANCE
    return {"role": "user", "content": text}


def _add_web_note_if_absent(messages: list) -> None:
    """Give a resumed session the same note a fresh one gets (its saved
    transcript may predate the feature). Mirrors
    _delegation_note._add_delegation_note_if_absent's marker-scan contract."""
    for m in messages:
        if (m.get("role") == "user" and isinstance(m.get("content"), str)
                and WEB_NOTE_MARKER in m["content"]):
            return
    note = _load_web_note()
    if note is not None:
        at = 1 if (messages and messages[0].get("role") == "system") else 0
        messages.insert(at, note)
