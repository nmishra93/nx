#!/usr/bin/env python3
"""Delegation steering: models left spawn_agent unused (grinding through
dozens of sequential reads themselves) unless the user explicitly asked for a
fan-out. Three prompt layers fix that, and this file guards each:

  1. the spawn_agent schema description carries PROACTIVELY + the trigger list
     (it's the only text sent every turn when NX_SUBAGENTS=1),
  2. a session-start [Delegation note:] paid ONLY in sub-agent-enabled sessions
     (_initial_messages / _add_delegation_note_if_absent),
  3. a runtime streak nudge staged by run_tool() after enough solo exploration
     calls without a spawn (re-arming: the fire resets the streak, so a later
     full run stages it again; silent when the tool isn't offered, flushed by
     _flush_pending_background_notice — see test_delegation_nudge.py).

No model/network round-trip.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")
for k in [k for k in os.environ if k.startswith("NX_")]:
    os.environ.pop(k, None)
os.environ["NX_ENV_FILE"] = "/dev/null"

import pytest


@pytest.fixture()
def nx_fresh(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("NX_")]:
        os.environ.pop(k, None)
    os.environ["NX_HOME"] = str(tmp_path / "nxhome")
    os.environ["NX_ENV_FILE"] = str(tmp_path / "env")
    os.environ["NX_SESSIONS_DIR"] = str(tmp_path / "nxhome" / "sessions")
    os.environ["NX_BASE_URL"] = "http://127.0.0.1:9/v1"
    os.environ["NX_MODEL"] = "test-model"
    os.environ["NX_API_KEY"] = "sk-test"
    # Keep any spawn synchronous: under the default background mode a
    # spawn_agent call here would register a real worker in the process-global
    # async registry and leak it into later test files (test_subagent_async
    # counts that registry).
    monkeypatch.setattr(os, "environ", os.environ)
    monkeypatch.setattr(sys, "argv", ["nx"])
    import nx
    # The old `importlib.reload(nx)` rebuilt nx's import-time state from this
    # fixture's env — most importantly the model source. Instead of a reload,
    # rebuild just that wiring: re-discover sources from the env we just set
    # and switch to the first one (binds st.client + st.MODEL).
    # resolve_model() reads NX_MODEL ("test-model"), so no network round-trip.
    from nx._sources import _discover_sources, switch_source
    _discover_sources()
    assert switch_source(nx._state.SOURCE_ORDER[0]), "fixture source wiring failed"
    # nx reads this knob through the MODULE ATTR first, falling back to the env
    # (see _subagent._is_async_default); the reload used to rebuild the attr
    # from this fixture's env. With the reload gone, pin it per-test instead:
    # NX_SUBAGENT_ASYNC=0 = foreground sub-loop. Keeping any spawn synchronous
    # also avoids registering real workers in the process-global async registry
    # (test_subagent_async counts that registry).
    monkeypatch.setattr(nx, "NX_SUBAGENT_ASYNC", 0, raising=False)
    yield nx
    # env rewind is universal (conftest); hidden state (_ASYNC_AGENTS, TLS,
    # pending notices) is reset by the autouse nx_state_reset fixture.


# --- layer 1: schema description ---------------------------------------------

def test_schema_description_carries_proactive_triggers(nx_fresh):
    schema = next(t for t in nx_fresh.TOOLS
                  if t["function"]["name"] == "spawn_agent")
    desc = schema["function"]["description"]
    assert "PROACTIVELY" in desc, desc
    # The triggers that were missing before: multi-file/multi-module work and
    # the one-call-per-question fan-out instruction.
    assert "one call per question" in desc or "ONE CALL PER QUESTION" in desc, desc
    assert "callers" in desc, desc


# --- layer 2: session-start note ----------------------------------------------

def test_delegation_note_injected_only_when_subagents_on(nx_fresh, monkeypatch):
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    msgs = nx_fresh._initial_messages()
    notes = [m for m in msgs if "[Delegation note:" in (m.get("content") or "")]
    assert len(notes) == 1, "fresh NX_SUBAGENTS=1 session must carry the note"
    assert notes[0]["role"] == "user"

    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 0, raising=False)
    msgs = nx_fresh._initial_messages()
    assert not [m for m in msgs if "[Delegation note:" in (m.get("content") or "")], \
        "sub-agents-disabled session must not pay for the note"


def test_delegation_note_not_duplicated_on_resume(nx_fresh, monkeypatch):
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    from nx._subagent import _add_delegation_note_if_absent
    msgs = [{"role": "system", "content": "sys"}]
    _add_delegation_note_if_absent(msgs)
    _add_delegation_note_if_absent(msgs)
    notes = [m for m in msgs if "[Delegation note:" in (m.get("content") or "")]
    assert len(notes) == 1, "note must be inserted at most once"
    # Inserted after the system message, not appended at the tail.
    assert msgs.index(notes[0]) == 1
    # Disabled: nothing added.
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 0, raising=False)
    bare = [{"role": "system", "content": "sys"}]
    _add_delegation_note_if_absent(bare)
    assert len(bare) == 1


# --- layer 0: the SYSTEM workflow's Investigate phase (0.180.0) -----------------

def test_system_investigate_phase_routes_broad_sweeps_to_subagents(nx_fresh):
    """The fourth steering layer, above the three below: SYSTEM §2 now says a
    BROAD sweep goes to a subagent when spawn_agent is offered, while the reads
    the parent must keep (a file it already has, one targeted search), the
    decisions, the edits and the final verification stay with it. Pinned on the
    Investigate section only — a reworded phase heading or a lost sentence moves
    the floor's meaning, not just its token count."""
    sys_txt = nx_fresh.SYSTEM
    start = sys_txt.index("## 2. Investigate")
    section = sys_txt[start:sys_txt.index("## 3.", start)]
    assert "spawn_agent" in section, section
    assert "Broad exploration" in section, section
    # The keep-with-parent half, which is what stops the phase from reading as
    # "delegate everything, verify nothing".
    assert "Keep with you" in section, section
    for keeps in ("decision", "edit", "verification"):
        assert keeps in section, f"{keeps} must stay with the parent: {section}"


def test_delegation_note_names_read_only_shell_as_delegable(nx_fresh):
    """The shell loophole the 0.180.0 counter closes is also closed in prose: the
    session-start note now lists read-only shell digging under the sweeps it
    tells the model to hand off."""
    from nx._delegation_note import DELEGATION_GUIDANCE
    assert "shell" in DELEGATION_GUIDANCE
    assert "spawn_agent" in DELEGATION_GUIDANCE


def test_bash_exploration_notice_is_resume_recognized(nx_fresh, monkeypatch):
    """The reset/resume contract for the new notice: `_apply_resumed_nudge_flags`
    seeds _DELEGATION_NUDGE_COUNT=1 from a transcript that already saw a
    delegation nudge, and it recognizes that by the phrase
    `_messages_show_prior_delegation_nudge` looks for. This notice rides the same
    slot, so it must keep carrying that phrase — otherwise resuming a session that
    was shell-nudged would re-fire after only `threshold` reads. Pinned on the
    helper, not the string constant, so rewording the notice fails HERE rather
    than in someone's resumed session."""
    from nx._session_preamble import (BASH_EXPLORATION_NOTICE,
                                      DELEGATION_STREAK_NOTICE,
                                      _messages_show_prior_delegation_nudge)
    for text in (BASH_EXPLORATION_NOTICE, DELEGATION_STREAK_NOTICE):
        assert _messages_show_prior_delegation_nudge(
            [{"role": "user", "content": text}]), text
    # and the counter seed itself still treats it as one fire. The flag is a
    # session-lifetime exempt scalar (not centrally drained), so seed it through
    # monkeypatch — the write must not leak to a later test on this worker.
    monkeypatch.setattr(nx_fresh.st, "_DELEGATION_NUDGE_COUNT", 0, raising=False)
    from nx._resume import _apply_resumed_nudge_flags
    _apply_resumed_nudge_flags([{"role": "user", "content": BASH_EXPLORATION_NOTICE}])
    assert nx_fresh.st._DELEGATION_NUDGE_COUNT == 1


# --- precedence: delegation owns exploration, PTC does not compete (0.180.0) ----

def test_delegation_notice_owns_the_turn_over_the_ptc_nudge(nx_fresh, tmp_path,
                                                            monkeypatch):
    """The collision, in the shape it actually happens: the notice slot is flushed
    only at the next model call, so a delegation notice staged earlier in the SAME
    turn (by the shell survey, or by the read streak) is still set while further
    reads follow — and those reads are exactly what would trip the PTC fan-out
    nudge. One says "hand the sweep to an agent", the other "put those reads in
    one script"; sending both into one turn is worse than either. Delegation owns
    the turn; PTC is deferred (flag NOT consumed), so it still gets a later turn
    of its own once the delegation note has been flushed."""
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    monkeypatch.setattr(nx_fresh, "NX_PTC", 1, raising=False)
    for slot, val in (("_READ_STREAK", 0), ("_BASH_EXPLORE_STREAK", 0),
                      ("_DELEGATION_NUDGE_COUNT", 0), ("_PTC_NUDGED", False),
                      ("_PTC_SOURCE_SHIPPED", True)):
        monkeypatch.setattr(nx_fresh.st, slot, val, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_PENDING_DELEGATION_NOTICE", None, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_PENDING_PTC_NOTICE", None, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)
    f = tmp_path / "probe.txt"
    f.write_text("x\n")

    # A delegation notice staged earlier this turn (what the shell stream's fire
    # leaves behind until the flush): ownership is by slot, not by call site.
    nx_fresh.st._PENDING_DELEGATION_NOTICE = "DELEG-STAGED"
    nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._READ_STREAK == 1
    nx_fresh.run_tool("read_file", {"path": str(f), "offset": 1, "limit": 1})
    assert nx_fresh.st._READ_STREAK == 2, "the PTC threshold is met on this call"
    assert nx_fresh.st._PENDING_PTC_NOTICE is None, \
        "PTC must not add a competing note to a delegation-owned turn"
    assert not nx_fresh.st._PTC_NUDGED, "the PTC nudge is deferred, not consumed"
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE == "DELEG-STAGED"

    # Next turn: the delegation note has been flushed, so PTC owns the reads.
    nx_fresh.st._PENDING_DELEGATION_NOTICE = None
    nx_fresh.run_tool("search_files", {"pattern": "x", "path": str(tmp_path)})
    assert nx_fresh.st._PTC_NUDGED
    assert "run_tools" in (nx_fresh.st._PENDING_PTC_NOTICE or "")


def test_ptc_nudge_still_owns_exploration_when_delegation_is_off(nx_fresh, tmp_path,
                                                                monkeypatch):
    """The other half of the precedence rule: with spawn_agent withheld there is
    nothing to delegate to, so the PTC fan-out nudge keeps its existing trigger
    (≥2 solo exploration reads) untouched."""
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 0, raising=False)
    monkeypatch.setattr(nx_fresh, "NX_PTC", 1, raising=False)
    for slot, val in (("_READ_STREAK", 0), ("_DELEGATION_NUDGE_COUNT", 0),
                      ("_PTC_NUDGED", False), ("_PTC_SOURCE_SHIPPED", True)):
        monkeypatch.setattr(nx_fresh.st, slot, val, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_PENDING_DELEGATION_NOTICE", None, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_PENDING_PTC_NOTICE", None, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)
    f = tmp_path / "probe.txt"
    f.write_text("x\n")
    nx_fresh.run_tool("read_file", {"path": str(f)})
    nx_fresh.run_tool("search_files", {"pattern": "x", "path": str(tmp_path)})
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE is None, \
        "no delegation nudge without the tool"
    assert nx_fresh.st._PTC_NUDGED
    assert "run_tools" in (nx_fresh.st._PENDING_PTC_NOTICE or "")


def test_shell_survey_never_triggers_the_ptc_nudge(nx_fresh, tmp_path, monkeypatch):
    """A shell survey belongs to neither PTC argument: it must not fire the
    `run_tools` note (that is what the separate counter is for), even with both
    tools offered."""
    from nx import _dispatch
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    monkeypatch.setattr(nx_fresh, "NX_PTC", 1, raising=False)
    for slot, val in (("_READ_STREAK", 0), ("_BASH_EXPLORE_STREAK", 0),
                      ("_DELEGATION_NUDGE_COUNT", 0), ("_PTC_NUDGED", False),
                      ("_PTC_SOURCE_SHIPPED", True)):
        monkeypatch.setattr(nx_fresh.st, slot, val, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_PENDING_DELEGATION_NOTICE", None, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_PENDING_PTC_NOTICE", None, raising=False)
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)
    for i in range(_dispatch._DELEGATION_NUDGE_THRESHOLD + 2):
        nx_fresh.run_tool("run_bash", {"command": f"cat missing-probe-{i}.txt"})
    assert not nx_fresh.st._PTC_NUDGED, "the shell stream must stay out of PTC"
    assert nx_fresh.st._PENDING_PTC_NOTICE is None
    # the shell stream did earn the delegation note instead
    assert "spawn_agent" in (nx_fresh.st._PENDING_DELEGATION_NOTICE or "")


# --- layer 3: runtime streak nudge --------------------------------------------

def _streak_reset(m, monkeypatch):
    # The old reload rebuilt these module globals per test; with the reload
    # gone, pin each via monkeypatch (auto-restored, so no cross-file leak).
    monkeypatch.setattr(m.st, "_READ_STREAK", 0, raising=False)
    monkeypatch.setattr(m.st, "_BASH_EXPLORE_STREAK", 0, raising=False)
    monkeypatch.setattr(m.st, "_DELEGATION_NUDGE_COUNT", 0, raising=False)
    monkeypatch.setattr(m.st, "_PENDING_DELEGATION_NOTICE", None, raising=False)


def test_streak_nudge_fires_after_threshold_reads(nx_fresh, tmp_path, monkeypatch):
    from nx._dispatch import _DELEGATION_NUDGE_THRESHOLD
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    _streak_reset(nx_fresh, monkeypatch)
    f = tmp_path / "probe.txt"
    f.write_text("x\n")
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)  # skip bg sweep
    for i in range(_DELEGATION_NUDGE_THRESHOLD - 1):
        nx_fresh.run_tool("read_file", {"path": str(f), "offset": i + 1, "limit": 1})
        assert nx_fresh.st._PENDING_DELEGATION_NOTICE is None
    nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE is not None, \
        "streak nudge should fire once the threshold is crossed"
    assert "spawn_agent" in nx_fresh.st._PENDING_DELEGATION_NOTICE
    # the fire resets the streak, so a single further read does NOT re-stage it
    # (re-fire needs a full 2x-threshold run — see test_delegation_nudge.py)
    assert nx_fresh.st._READ_STREAK == 0
    assert nx_fresh.st._DELEGATION_NUDGE_COUNT == 1
    monkeypatch.setattr(nx_fresh.st, "_PENDING_DELEGATION_NOTICE", None, raising=False)
    nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE is None, \
        "a lone read after a fire must not re-stage the nudge"


def test_spawn_agent_resets_streak(nx_fresh, tmp_path, monkeypatch):
    from nx._dispatch import _DELEGATION_NUDGE_THRESHOLD
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    _streak_reset(nx_fresh, monkeypatch)
    f = tmp_path / "probe.txt"
    f.write_text("x\n")
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)
    for _ in range(_DELEGATION_NUDGE_THRESHOLD - 1):
        nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._READ_STREAK == _DELEGATION_NUDGE_THRESHOLD - 1
    # A spawn resets the counter. No client is configured, so the real
    # spawn_agent returns an ERROR string — the reset is bookkeeping and
    # happens regardless of the result.
    nx_fresh.run_tool("spawn_agent", {"instruction": "x"})
    assert nx_fresh.st._READ_STREAK == 0
    nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE is None


def test_streak_silent_when_subagents_disabled(nx_fresh, tmp_path, monkeypatch):
    from nx._dispatch import _DELEGATION_NUDGE_THRESHOLD
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 0, raising=False)
    _streak_reset(nx_fresh, monkeypatch)
    f = tmp_path / "probe.txt"
    f.write_text("x\n")
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)
    for _ in range(_DELEGATION_NUDGE_THRESHOLD + 2):
        nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE is None, \
        "no nudge toward a tool the session doesn't offer"
    assert not nx_fresh.st._DELEGATION_NUDGE_COUNT


def test_threshold_zero_disables_nudge(nx_fresh, tmp_path, monkeypatch):
    from nx import _dispatch
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 1, raising=False)
    _streak_reset(nx_fresh, monkeypatch)
    monkeypatch.setattr(_dispatch, "_DELEGATION_NUDGE_THRESHOLD", 0)
    f = tmp_path / "probe.txt"
    f.write_text("x\n")
    monkeypatch.setattr(nx_fresh.st, "_BG_SCAN_DONE", True)
    for _ in range(3):
        nx_fresh.run_tool("read_file", {"path": str(f)})
    assert nx_fresh.st._PENDING_DELEGATION_NOTICE is None


def test_nudge_flushed_into_messages_once(nx_fresh, monkeypatch):
    from nx._compress import _flush_pending_background_notice
    monkeypatch.setattr(nx_fresh.st, "_PENDING_DELEGATION_NOTICE", "DELEG-NOTE", raising=False)
    msgs: list = []
    _flush_pending_background_notice(msgs)
    assert msgs and msgs[-1]["content"] == "DELEG-NOTE"
    msgs2: list = []
    _flush_pending_background_notice(msgs2)
    assert msgs2 == [], "staged notice must be consumed exactly once"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
