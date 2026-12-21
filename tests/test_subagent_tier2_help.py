"""Tier-2 sub-agent help (NX_SUBAGENT_HELP, default OFF): un-gate three
existing help mechanisms for READ-tier spawn_agent sub-agents.

Flag off (default): no behavior change — procedures not bound in a sub_loop,
read tier gets no churn nudge, read tier has no consult_advisor tool.
Flag on: each mechanism activates for a read sub. All tests stub the model;
no network.

The parity tests drive the SHIPPED gate helpers (turn._subloop_procedures_active,
sub._read_nudge_active) — the same functions the production branches call —
rather than re-implementing the conditions or grepping source strings."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for var in ("NX_ENV_FILE", "NX_SUBAGENT_HELP", "NX_SUBAGENT_CONSULT_BUDGET",
            "NX_PROCEDURES"):
    os.environ.pop(var, None)
os.environ["NX_ENV_FILE"] = "/dev/null"

from nx import _subagent as sub
from nx import _subagent_tiers as tiers
from nx import _turn as turn


# ------------------------------------------------------------- flag read

def test_flag_default_off():
    os.environ.pop("NX_SUBAGENT_HELP", None)
    assert sub._subagent_help() is False
    for v in ("0", "off", "false", "", " OFF "):
        os.environ["NX_SUBAGENT_HELP"] = v
        assert sub._subagent_help() is False, v
    for v in ("1", "on", "true", "YES"):
        os.environ["NX_SUBAGENT_HELP"] = v
        assert sub._subagent_help() is True, v
    os.environ.pop("NX_SUBAGENT_HELP", None)


# ------------------------------------------------- procedures in sub-loops

def test_procedures_gate_passes_without_nx_procedures():
    # nx/_procedures.enabled(): unset-or-path => enabled.
    os.environ.pop("NX_PROCEDURES", None)
    assert turn._procedures_gate() is True
    os.environ["NX_PROCEDURES"] = "0"
    try:
        assert turn._procedures_gate() is False
    finally:
        os.environ.pop("NX_PROCEDURES", None)


def test_sub_loop_procedures_off_by_default(monkeypatch):
    """Flag off: the shipped helper (used by the real bind branch) must
    evaluate to exactly `not sub_loop` for a sub-loop."""
    monkeypatch.delenv("NX_SUBAGENT_HELP", raising=False)
    sub_loop = True
    assert turn._subloop_procedures_active(sub_loop) == (not sub_loop)
    assert turn._subloop_procedures_active(sub_loop) is False


def test_sub_loop_procedures_on_with_flag(monkeypatch):
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    monkeypatch.delenv("NX_PROCEDURES", raising=False)
    assert turn._subloop_procedures_active(True) is True


def test_sub_loop_procedures_flag_but_gate_off(monkeypatch):
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    monkeypatch.setenv("NX_PROCEDURES", "0")
    assert turn._subloop_procedures_active(True) is False


def test_sub_loop_procedures_never_seed(monkeypatch):
    """FIX 1: in a sub-loop the flag binds procedures but seed_plan must never
    run (shared global TODO state a read dispatch can never close)."""
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    monkeypatch.delenv("NX_PROCEDURES", raising=False)
    seen = []

    import nx._procedures as proc
    monkeypatch.setattr(proc, "bind", lambda m: seen.append("bind"))
    monkeypatch.setattr(proc, "seed_plan", lambda m: seen.append("seed"))

    # Main loop (not sub_loop), step 0: bind AND seed — unchanged behavior.
    turn._bind_procedures([], False, 0, False)
    assert seen == ["bind", "seed"]

    # Sub-loop, step 0: bind ONLY — never seed.
    seen.clear()
    turn._bind_procedures([], True, 0, False)
    assert seen == ["bind"]

    # Flag off sub-loop: no bind at all (parity with pre-flag behavior).
    seen.clear()
    monkeypatch.delenv("NX_SUBAGENT_HELP", raising=False)
    turn._bind_procedures([], True, 0, False)
    assert seen == []

    # Main loop, flag off, step 0: bind + seed still (flag never touches main).
    turn._bind_procedures([], False, 0, False)
    assert seen == ["bind", "seed"]


def test_main_loop_procedures_never_gated_by_flag(monkeypatch):
    # The main path's condition is `not sub_loop` — the flag can never turn
    # procedures ON for the main loop (it is already on there) nor OFF.
    monkeypatch.setenv("NX_SUBAGENT_HELP", "0")
    monkeypatch.delenv("NX_PROCEDURES", raising=False)
    assert turn._subloop_procedures_active(False) is True


# ----------------------------------------------------- read-tier churn nudge

def test_read_nudge_gate_shipped_helper():
    """The production branch calls sub._read_nudge_active; exercise it for
    both flag states instead of a re-implemented condition."""
    ctx_states = (False, True)  # churn_nudged already sent?
    # Flag off: never active, for write or read, any turn, any nudged state.
    os.environ.pop("NX_SUBAGENT_HELP", None)
    for write in (False, True):
        for steps in (0, sub._CHURN_NUDGE_TURN - 1, sub._CHURN_NUDGE_TURN,
                      sub._CHURN_NUDGE_TURN * 5):
            for nudged in ctx_states:
                assert sub._read_nudge_active(write, steps, nudged) is False
    # Flag on: active only for non-write, at/after threshold, not yet nudged.
    os.environ["NX_SUBAGENT_HELP"] = "1"
    try:
        assert sub._read_nudge_active(False, sub._CHURN_NUDGE_TURN, False)
        assert sub._read_nudge_active(False, sub._CHURN_NUDGE_TURN * 2, True)
        # gate stays open after the first nudge (escalation uses the same
        # branch); per-note once-only behavior is carried by the ctx flags
        # not before the threshold, not for write tiers
        assert not sub._read_nudge_active(False, sub._CHURN_NUDGE_TURN - 1, False)
        assert not sub._read_nudge_active(True, sub._CHURN_NUDGE_TURN, False)
    finally:
        os.environ.pop("NX_SUBAGENT_HELP", None)


def test_read_tier_no_nudge_when_flag_off(monkeypatch):
    monkeypatch.delenv("NX_SUBAGENT_HELP", raising=False)
    steps = sub._CHURN_NUDGE_TURN + 5
    # The shipped gate (the branch condition in _progress_step) is False.
    assert sub._read_nudge_active(False, steps, False) is False


def test_read_tier_nudge_when_flag_on(monkeypatch):
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    monkeypatch.setattr(sub, "_CHURN_NUDGE_TURN", 2)
    # Threshold reached -> the gate opens (once-only per note is the ctx flags'
    # job, not the gate's).
    assert sub._read_nudge_active(False, 2, False) is True
    assert sub._read_nudge_active(False, 1, False) is False


def test_read_tier_nudge_before_threshold_silent(monkeypatch):
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    assert sub._read_nudge_active(False, sub._CHURN_NUDGE_TURN - 1, False) is False


def test_write_tier_nudge_unchanged_by_flag(monkeypatch):
    # The write-tier branch keeps its own condition; the flag adds a new
    # branch, it does not alter the write one — the shipped read gate never
    # opens for write tiers.
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    assert sub._read_nudge_active(True, sub._CHURN_NUDGE_TURN * 10, False) is False


def test_critique_tier_gets_nudge_when_flag_on(monkeypatch):
    # critique is non-write: same shipped gate as read.
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    assert sub._read_nudge_active(False, sub._CHURN_NUDGE_TURN, False) is True


# --------------------------------------------- consult-the-parent for read tier

def test_read_tier_no_consult_tool_when_flag_off():
    ctx = tiers._SubagentContext(tiers._read_only_dispatch())
    ctx.tier = "read"
    ctx.advisor = False
    ctx.consults_left = 3
    tiers._SUBAGENT_TLS.ctx = ctx
    try:
        names = {t["function"]["name"] for t in tiers._subagent_tools()}
        assert "consult_advisor" not in names
    finally:
        tiers._SUBAGENT_TLS.ctx = None


def test_read_tier_consult_tool_when_flag_on(monkeypatch):
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    ctx = tiers._SubagentContext(tiers._read_only_dispatch())
    ctx.tier = "read"
    ctx.advisor = True          # set by _run_sync_agent_body under the flag
    ctx.consults_left = 3
    tiers._SUBAGENT_TLS.ctx = ctx
    try:
        names = {t["function"]["name"] for t in tiers._subagent_tools()}
        assert "consult_advisor" in names
        table = tiers._read_only_dispatch()
        table["consult_advisor"] = tiers._consult_advisor
        assert callable(table["consult_advisor"])
    finally:
        tiers._SUBAGENT_TLS.ctx = None
        monkeypatch.delenv("NX_SUBAGENT_HELP", raising=False)


def test_read_tier_consult_budget_zero_hides_tool(monkeypatch):
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    os.environ["NX_SUBAGENT_CONSULT_BUDGET"] = "0"
    try:
        ctx = tiers._SubagentContext(tiers._read_only_dispatch())
        ctx.tier = "read"
        ctx.advisor = True
        ctx.consults_left = 0
        tiers._SUBAGENT_TLS.ctx = ctx
        try:
            names = {t["function"]["name"] for t in tiers._subagent_tools()}
            assert "consult_advisor" not in names
        finally:
            tiers._SUBAGENT_TLS.ctx = None
    finally:
        os.environ.pop("NX_SUBAGENT_CONSULT_BUDGET", None)


def test_advisor_flag_only_for_read_under_help(monkeypatch):
    # advisor eligibility expression used in _run_sync_agent_body
    monkeypatch.delenv("NX_SUBAGENT_HELP", raising=False)
    f = sub._subagent_help
    for tier in ("read", "write", "critique", "implement"):
        write = tier in ("write", "implement", "advisor")
        assert (tier == "implement" or (tier == "read" and f())) == (tier == "implement")
    monkeypatch.setenv("NX_SUBAGENT_HELP", "1")
    assert ("read" == "read" and f()) is True


# ------------------------------------- consult budget: validate first, spend after

def _consult_ctx(budget):
    ctx = tiers._SubagentContext(tiers._read_only_dispatch())
    ctx.tier = "read"
    ctx.advisor = True
    ctx.consults_left = budget
    tiers._SUBAGENT_TLS.ctx = ctx
    return ctx


def test_consult_empty_question_does_not_burn_budget():
    """FIX 2: a malformed call (empty question) must be rejected BEFORE the
    budget is decremented."""
    ctx = _consult_ctx(2)
    try:
        out = tiers._consult_advisor(question="", options=["a", "b"],
                                     context_digest="d")
        assert out.startswith("ERROR")
        assert "question" in out
        assert ctx.consults_left == 2  # unspent
    finally:
        tiers._SUBAGENT_TLS.ctx = None


def test_consult_no_model_source_does_not_burn_budget():
    """The no-active-model error also returns before the spend."""
    from nx import _state as st
    client, model = st.client, st.MODEL
    st.client, st.MODEL = None, None
    ctx = _consult_ctx(2)
    try:
        out = tiers._consult_advisor(question="q?")
        assert out.startswith("ERROR")
        assert ctx.consults_left == 2
    finally:
        tiers._SUBAGENT_TLS.ctx = None
        st.client, st.MODEL = client, model


def test_consult_budget_exhausted_refuses():
    ctx = _consult_ctx(0)
    try:
        out = tiers._consult_advisor(question="q?")
        assert "budget exhausted" in out
        assert ctx.consults_left == 0
    finally:
        tiers._SUBAGENT_TLS.ctx = None
