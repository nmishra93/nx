"""Structured sub-agent result delivery: the parent receives the child's
conclusion and evidence, not an arbitrary prefix of a long report."""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")

import pytest

import nx
import nx._subagent as S


def test_parse_and_strip_result_block():
    answer = (
        "Long investigation narrative.\n"
        "RESULT:\n"
        "summary: The loop exits through the cap branch.\n"
        "citations:\n"
        "- `nx/_subagent.py:286`\n"
        "- nx/not_a_real_file_9f3a.py:1\n"
        "next: Verify the cap path with a test.\n"
        "EXIT_STATE: DONE\n"
    )
    fields, prose = S._extract_result(answer)
    assert fields is not None
    assert fields["summary"] == "The loop exits through the cap branch."
    assert "nx/_subagent.py:286" in fields["citations"]
    assert all("not_a_real" not in c for c in fields["citations"])
    assert fields["next"] == "Verify the cap path with a test."
    assert "RESULT:" not in prose and "EXIT_STATE" not in prose
    assert "Long investigation narrative." in prose


def test_result_block_on_partial_answer_is_used():
    answer = (
        "Interim notes that would normally be cut off before the conclusion. "
        + ("detail " * 200)
        + "\nRESULT:\n"
        "summary: Found the root cause before the budget ran out.\n"
        "citations:\n- nx/_subagent.py:286\n"
    )
    fields, _ = S._extract_result(answer)
    assert fields is not None
    rendered = S._result_summary(fields, answer, 600)
    assert "Found the root cause" in rendered
    assert "detail detail" not in rendered
    assert len(rendered) <= 600


def test_unstructured_answer_falls_back_to_prefix():
    answer = "x" * 2000
    fields, prose = S._extract_result(answer)
    assert fields is None
    assert prose == answer
    assert S._result_summary(None, answer, 100) == "x" * 100


def _tool_universe():
    """Every name a prompt could plausibly advertise as a tool.

    Includes the live TOOLS, retired-but-dispatchable names, and the
    sub-agent-only consult_advisor. Scanning against this explicit universe is
    deterministic and catches both backticked and bare-prose tool names;
    a generic snake_case regex would flag ordinary words like "path_scope".
    """
    names = {t["function"]["name"] for t in nx.TOOLS}
    names.update(getattr(nx, "_EXTRA_TOOL_SCHEMAS", ()) and
                 {t["function"]["name"] for t in nx._EXTRA_TOOL_SCHEMAS} or set())
    names.update({"list_dir", "git_status", "git_diff", "git_log", "sed_edit",
                  "duckdb", "consult_advisor", "final_answer"})
    return names


def _named_tools(prompt, universe):
    found = set()
    for name in universe:
        if re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) +
                     r"(?![A-Za-z0-9_])", prompt):
            found.add(name)
    return found


def _tier_tools(write, tier):
    from nx._subagent_tiers import (_SubagentContext, _SUBAGENT_TLS,
                                    _subagent_tools)
    prev = getattr(_SUBAGENT_TLS, "ctx", None)
    ctx = _SubagentContext({}, write=write)
    ctx.tier = tier
    if tier == "implement":
        ctx.advisor = True
        ctx.consults_left = 3
    _SUBAGENT_TLS.ctx = ctx
    try:
        return {t["function"]["name"] for t in _subagent_tools()}
    finally:
        _SUBAGENT_TLS.ctx = prev


def test_prompt_tools_match_tier_toolsets():
    """Prompts must not advertise tools the tier cannot call."""
    import nx._prompts as P

    universe = _tool_universe()
    # Explicit, reasoned exceptions. Both appear only in negative sentences
    # ("no delete_file", "no nested spawn_agent") and are genuinely refused.
    negated = {"delete_file", "spawn_agent"}
    checks = [
        ("read", P.SUBAGENT_SYSTEM, False, "read"),
        ("write", P.SUBAGENT_WRITE_SYSTEM, True, "write"),
        ("implement", P.SUBAGENT_IMPLEMENT_SYSTEM, True, "implement"),
        ("build_package", P.BUILD_PACKAGE_SYSTEM, True, "implement"),
        ("critique", P.CRITIQUE_SYSTEM, False, "critique"),
    ]
    for label, prompt, write, tier in checks:
        offered = _tier_tools(write, tier)
        named = _named_tools(prompt, universe) - negated
        assert named, f"{label}: extractor found no tool names (vacuous test)"
        assert not (named - offered), (label, sorted(named - offered))


def test_prompt_tool_parity_detects_a_planted_tool():
    """Anti-vacuity: the extractor must catch a tool absent from the tier."""
    universe = _tool_universe()
    planted = _named_tools("Use `sed_edit` for this", universe)
    assert "sed_edit" in planted
    offered = _tier_tools(True, "write")
    assert planted - offered == {"sed_edit"}


def test_critique_tool_offered_names_are_real():
    from nx._prompts import CRITIQUE_SYSTEM
    offered = _tier_tools(False, "critique")
    for name in ("read_file", "search_files", "run_bash"):
        assert name in offered
    assert "git_diff" not in CRITIQUE_SYSTEM
    assert "sed_edit" not in CRITIQUE_SYSTEM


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
    os.environ["NX_SUBAGENT_ASYNC"] = "0"
    monkeypatch.setattr(sys, "argv", ["nx"])
    from nx._sources import _discover_sources, switch_source
    _discover_sources()
    assert switch_source(nx._state.SOURCE_ORDER[0])
    monkeypatch.setattr(nx, "NX_SUBAGENT_ASYNC", 0, raising=False)
    monkeypatch.setattr(nx, "NX_SUBAGENT_SYNC_INLINE", 0, raising=False)
    monkeypatch.setattr(nx._state, "SESSION_HOME", str(tmp_path), raising=False)
    yield nx


def test_sync_result_uses_summary_and_keeps_report_path(nx_fresh, monkeypatch):
    answer = ("x" * 2000) + (
        "\nRESULT:\n"
        "summary: The answer is 42, with evidence.\n"
        "citations:\n- nx/_subagent.py:286\n"
        "EXIT_STATE: DONE\n"
    )
    monkeypatch.setattr(S, "_run_sync_agent_body",
                        lambda *a, **k: answer)
    out = S.spawn_agent("question", async_=False)
    assert "The answer is 42" in out
    assert "x" * 100 not in out
    assert "Full report: " in out
    path = out.split("Full report: ", 1)[1].split(" —", 1)[0].strip()
    assert os.path.isfile(path)
    assert "x" * 2000 in open(path, encoding="utf-8").read()


def test_background_note_uses_summary(nx_fresh, monkeypatch):
    answer = ("x" * 2000) + (
        "\nRESULT:\nsummary: The background conclusion is visible.\n"
        "EXIT_STATE: DONE\n"
    )
    monkeypatch.setattr(S, "_run_sync_agent_body",
                        lambda *a, **k: answer)
    out = S.spawn_agent("question", async_=True)
    jid = out.split("job ")[1].split("\n")[0]
    from nx import _state as st
    deadline = __import__("time").time() + 10
    note = None
    while __import__("time").time() < deadline:
        note = getattr(st, "_PENDING_SUBAGENT_NOTICE", None)
        if note:
            break
        __import__("time").sleep(0.01)
    assert note and "The background conclusion is visible" in note, note
    assert jid in note
    assert "x" * 100 not in note
    st._PENDING_SUBAGENT_NOTICE = None
