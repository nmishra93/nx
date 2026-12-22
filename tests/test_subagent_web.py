"""NX_SUBAGENT_WEB: web_fetch inside a sub-agent (read/write/implement tiers),
its critique-tier exclusion, and the parent-side traffic rule (multi-query web
research goes to spawn_agent so fetched pages never enter the parent context).

The gate is the AND of NX_SUBAGENT_WEB (default 1) and the parent's own web
(NX_WEBFETCH != 0): an offline parent has no web_fetch schema in nx.TOOLS to hand
down. Contracts pinned here: the offered schema list and the dispatch table move
together (an agent is never shown a schema its dispatch would refuse, never given
a dispatch entry behind no schema), the spawn-time system clause tracks the same
condition, and the [Web note:] delegation clause appears only when the hand-off
target actually exists.

Every knob is set through monkeypatch.setattr, never by assigning onto the module:
these are process-global attributes on an already-imported `nx`, and a bare
assignment leaks into whatever test file pytest runs next (it did — a leaked
NX_SUBAGENT_WRITE broke test_subagent.py's forbidden-tool assertion).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")
for k in [k for k in os.environ if k.startswith("NX_")]:
    os.environ.pop(k, None)
os.environ["NX_ENV_FILE"] = "/dev/null"

import pytest  # noqa: E402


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
    monkeypatch.setattr(os, "environ", os.environ)
    monkeypatch.setattr(sys, "argv", ["nx"])
    import nx
    from nx._sources import _discover_sources, switch_source
    _discover_sources()
    assert switch_source(nx._state.SOURCE_ORDER[0]), "fixture source wiring failed"
    # Deterministic baseline for this file: parent web on, sub-agents on, with
    # NX_SUBAGENT_WEB left at its default so each test flips exactly one knob.
    monkeypatch.setattr(nx, "WEBFETCH_ENABLED", 1, raising=False)
    monkeypatch.setattr(nx, "NX_SUBAGENTS", 1, raising=False)
    monkeypatch.setattr(nx, "NX_SUBAGENT_WEB", 1, raising=False)
    yield nx


def _tier_tools(nx_mod, write=False, tier="read", advisor=False):
    """Offered schema names under a context of the given tier."""
    from nx._subagent_tiers import _SubagentContext, _SUBAGENT_TLS, _subagent_tools
    prev = getattr(_SUBAGENT_TLS, "ctx", None)
    ctx = _SubagentContext({}, write=write)
    ctx.tier = tier
    if advisor:
        ctx.advisor = True
        ctx.consults_left = 3
    _SUBAGENT_TLS.ctx = ctx
    try:
        return {t["function"]["name"] for t in _subagent_tools()}
    finally:
        _SUBAGENT_TLS.ctx = prev


def test_default_offers_web_fetch(nx_fresh):
    from nx._subagent import _subagent_web_enabled
    assert _subagent_web_enabled() is True
    assert "web_fetch" in _tier_tools(nx_fresh)


def test_write_and_implement_tiers_get_web(nx_fresh):
    assert "web_fetch" in _tier_tools(nx_fresh, write=True, tier="write")
    assert "web_fetch" in _tier_tools(nx_fresh, write=True, tier="implement",
                                      advisor=True)


def test_critique_tier_never_gets_web(nx_fresh, monkeypatch):
    """The reviewer reads the diff in front of it: web_fetch stays out of both
    its schema list and its dispatch table, even with the write grant on."""
    from nx._subagent import _critique_tier_dispatch, _READ_ONLY_TOOL_NAMES
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENT_WRITE", 1)
    assert "web_fetch" not in _tier_tools(nx_fresh, tier="critique")
    table = _critique_tier_dispatch()
    assert "web_fetch" not in table
    assert set(table) == set(_READ_ONLY_TOOL_NAMES)


def test_off_flag_removes_web_everywhere(nx_fresh, monkeypatch):
    from nx._subagent import (_read_only_dispatch, _write_tier_dispatch,
                              _subagent_web_enabled, SUBAGENT_SYSTEM,
                              subagent_system_prompt)
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENT_WEB", 0)
    assert _subagent_web_enabled() is False
    assert "web_fetch" not in _tier_tools(nx_fresh)
    assert "web_fetch" not in _read_only_dispatch()
    assert "web_fetch" not in _write_tier_dispatch()
    # The spawn-time clause follows the same condition: no phantom tool talk.
    assert subagent_system_prompt(SUBAGENT_SYSTEM) == SUBAGENT_SYSTEM


def test_parent_web_off_means_no_subagent_web(nx_fresh, monkeypatch):
    """NX_WEBFETCH=0 removes the schema from the catalog entirely, so the
    sub-agent gate must read as off no matter what it is set to."""
    from nx._subagent import _subagent_web_enabled
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENT_WEB", 1)
    monkeypatch.setattr(nx_fresh, "WEBFETCH_ENABLED", 0)
    assert _subagent_web_enabled() is False
    assert "web_fetch" not in _tier_tools(nx_fresh)


def test_env_fallback_when_attr_missing(nx_fresh, monkeypatch):
    """The gate honors the env var when the live attribute is absent (the
    _write_tier_enabled fallback shape)."""
    import nx as _m
    from nx._subagent import _subagent_web_enabled
    monkeypatch.delattr(_m, "NX_SUBAGENT_WEB", raising=False)
    monkeypatch.setenv("NX_SUBAGENT_WEB", "0")
    assert _subagent_web_enabled() is False
    monkeypatch.setenv("NX_SUBAGENT_WEB", "1")
    assert _subagent_web_enabled() is True


def test_schema_and_dispatch_move_together(nx_fresh, monkeypatch):
    """The read tier's dispatch keys must equal its offered schema names under
    either setting of the gate — the invariant _subagent_tools()'s docstring
    states ("never shown a schema its dispatch would refuse") that no existing
    test pinned outside the critique tier."""
    from nx._subagent import _read_only_dispatch
    for web in (True, False):
        monkeypatch.setattr(nx_fresh, "NX_SUBAGENT_WEB", 1 if web else 0)
        offered = _tier_tools(nx_fresh)
        table = set(_read_only_dispatch())
        assert table == offered, (web, sorted(table ^ offered))
        assert ("web_fetch" in table) is web


def test_system_prompt_clause_tracks_gate(nx_fresh, monkeypatch):
    from nx._subagent import (SUBAGENT_SYSTEM, SUBAGENT_WEB_CLAUSE,
                              subagent_system_prompt)
    assert "web_fetch" in SUBAGENT_WEB_CLAUSE
    out = subagent_system_prompt(SUBAGENT_SYSTEM)
    assert out.startswith(SUBAGENT_SYSTEM) and "web_fetch" in out
    # critique: never the clause, even with the gate on
    assert subagent_system_prompt(SUBAGENT_SYSTEM, critique=True) == SUBAGENT_SYSTEM
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENT_WEB", 0)
    assert subagent_system_prompt(SUBAGENT_SYSTEM) == SUBAGENT_SYSTEM


# --- parent-side: the [Web note:] research-delegation clause ------------------

def test_web_note_carries_delegation_clause(nx_fresh):
    import nx._webnote as w
    note = w._load_web_note()
    assert note is not None
    assert "spawn_agent" in note["content"]
    assert "literature" in note["content"]  # the research trigger is named


def test_web_note_omits_clause_without_subagents(nx_fresh, monkeypatch):
    import nx._webnote as w
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENTS", 0)
    note = w._load_web_note()
    assert note is not None and "spawn_agent" not in note["content"]


def test_web_note_omits_clause_when_subagent_web_off(nx_fresh, monkeypatch):
    import nx._webnote as w
    monkeypatch.setattr(nx_fresh, "NX_SUBAGENT_WEB", 0)
    note = w._load_web_note()
    assert note is not None and "spawn_agent" not in note["content"]


def test_web_note_omits_clause_when_parent_offline(nx_fresh, monkeypatch):
    import nx._webnote as w
    monkeypatch.setattr(nx_fresh, "WEBFETCH_ENABLED", 0)
    assert w._load_web_note() is None  # the existing contract is untouched


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
