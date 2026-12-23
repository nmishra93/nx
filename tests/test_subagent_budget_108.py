"""0.108.7: the sub-agent budget-exhaustion fixes.

1. Finish/partial [Runtime note]s carry `turns/max_turns` so a turn-capped
   agent is visibly budget-spent, not silently "finished".
2. A write/implement agent that reports done but left no edits (clean tree,
   unmoved worktree HEAD) is downgraded to partial with a plan-not-change
   note — the seen-live "reconnaissance agent reports a plan as if complete".
3. `list_async_agents()` carries turns/max_turns/tier so /bg can show live
   `turn N/M` progress for background agents.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")

import pytest  # noqa: E402

import nx  # noqa: E402
import nx._state as st  # noqa: E402
import nx._subagent as S  # noqa: E402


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
    monkeypatch.setattr(sys, "argv", ["nx"])
    import importlib
    import nx as nxmod
    importlib.reload(nxmod)
    yield nxmod
    from nx import _subagent
    with _subagent._ASYNC_LOCK:
        _subagent._ASYNC_AGENTS.clear()
    for k in ("NX_HOME", "NX_SESSIONS_DIR", "NX_BASE_URL", "NX_MODEL",
              "NX_API_KEY"):
        os.environ.pop(k, None)


def _pending_note():
    return S._notices.get(S._PENDING_NOTICE_KEY)


def _seed(job_id, max_turns=250, tier="implement", status="done"):
    S._ASYNC_AGENTS[job_id] = {
        "instruction": "do the thing", "status": status, "answer": None,
        "started": 0.0, "announced": False,
        "max_turns": max_turns, "tier": tier, "turns": 0,
    }
    return S._ASYNC_AGENTS[job_id]


# --- fix 1: turn counts in the finish notes ---------------------------------

def test_done_note_carries_turn_counts(nx_fresh, monkeypatch):
    rec = _seed("job-t1")
    rec["answer"] = "all done"
    rec["turns"] = 40
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._stage_subagent_answer("job-t1")
    note = _pending_note() or ""
    assert "after 40/250 turns" in note, note
    assert "finished" in note


def test_partial_note_carries_turn_counts(nx_fresh, monkeypatch):
    rec = _seed("job-t2", status="partial")
    rec["answer"] = "halfway"
    rec["turns"] = 250
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._stage_subagent_answer("job-t2")
    note = _pending_note() or ""
    assert "after 250/250 turns" in note, note
    assert "PARTIAL" in note


# --- fix 2: prose-only write agent downgraded to partial ---------------------

def _repo(tmp_path):
    r = subprocess.run(["git", "-C", str(tmp_path), "init", "-q"],
                       capture_output=True)
    assert r.returncode == 0
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@t"],
                   capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"],
                   capture_output=True)
    (tmp_path / "nx").mkdir()
    (tmp_path / "nx" / "mod.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "base"],
                   capture_output=True)


def test_prose_only_implement_agent_downgraded(tmp_path, monkeypatch):
    _repo(tmp_path)
    st.PROJECT_ROOT = str(tmp_path)
    st.PROJECT_ROOT_IS_GIT = True
    nx.NX_SUBAGENT_WRITE = 1
    nx.NX_SUBAGENT_WORKTREE = 0
    # the agent "finished" with a plan and never touched the tree
    monkeypatch.setattr(S, "_run_sync_agent_body",
                        lambda instruction, max_turns, tier="read", scope=None,
                        worktree=None, job_id=None, **_:
                        "Here is my plan: 1. edit foo 2. edit bar")
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._ASYNC_AGENTS["job-p1"] = {"status": "running", "answer": None,
                                 "instruction": "implement it",
                                 "announced": False, "max_turns": 250,
                                 "tier": "implement", "turns": 0}
    S._run_async_agent("job-p1", "implement it", 250, tier="implement")
    rec = S._ASYNC_AGENTS["job-p1"]
    assert rec["status"] == "partial", rec["answer"]
    assert "plan, not a completed change" in rec["answer"]


def test_implement_agent_with_edits_stays_done(tmp_path, monkeypatch):
    _repo(tmp_path)
    st.PROJECT_ROOT = str(tmp_path)
    st.PROJECT_ROOT_IS_GIT = True
    nx.NX_SUBAGENT_WRITE = 1
    nx.NX_SUBAGENT_WORKTREE = 0

    def editing_body(instruction, max_turns, tier="read", scope=None,
                     worktree=None, job_id=None, **_):
        (tmp_path / "nx" / "mod.py").write_text("x = 2  # edited\n")
        return "done, edited nx/mod.py"

    monkeypatch.setattr(S, "_run_sync_agent_body", editing_body)
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._ASYNC_AGENTS["job-p2"] = {"status": "running", "answer": None,
                                 "instruction": "implement it",
                                 "announced": False, "max_turns": 250,
                                 "tier": "implement", "turns": 0}
    S._run_async_agent("job-p2", "implement it", 250, tier="implement")
    rec = S._ASYNC_AGENTS["job-p2"]
    assert rec["status"] == "done", rec["answer"]
    assert "plan, not a completed change" not in rec["answer"]


def test_read_tier_agent_skips_outcome_check(nx_fresh, monkeypatch):
    # read agents legitimately produce prose with no edits — never downgraded
    called = []
    monkeypatch.setattr(S, "_agent_made_edits",
                        lambda *a: called.append(a) or False)
    monkeypatch.setattr(S, "_run_sync_agent_body",
                        lambda instruction, max_turns, tier="read", scope=None,
                        worktree=None, job_id=None, **_: "findings: X is in nx/_x.py")
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._ASYNC_AGENTS["job-r"] = {"status": "running", "answer": None,
                                "instruction": "find X", "announced": False,
                                "max_turns": 100, "tier": "read", "turns": 0}
    S._run_async_agent("job-r", "find X", 100, tier="read")
    assert called == [], "outcome check must not run for read-tier agents"
    assert S._ASYNC_AGENTS["job-r"]["status"] == "done"


# --- fix 3: progress fields in list_async_agents -----------------------------

def test_list_async_agents_carries_progress(nx_fresh):
    _seed("job-l1", max_turns=100, tier="read")
    S._ASYNC_AGENTS["job-l1"]["turns"] = 37
    rows = {r["id"]: r for r in S.list_async_agents()}
    row = rows["job-l1"]
    assert row["turns"] == 37 and row["max_turns"] == 100
    assert row["tier"] == "read"


# --- helpers ------------------------------------------------------------------

def test_agent_made_edits_detects_dirty_tree(tmp_path):
    _repo(tmp_path)
    base = S._git_head(str(tmp_path))
    # A real edit: dirty tree -> edits, even though HEAD is unmoved.
    (tmp_path / "nx" / "mod.py").write_text("x = 2  # edited\n")
    assert S._agent_made_edits(str(tmp_path), base)
    # Unchanged content: porcelain empty AND HEAD unmoved -> no edits.
    (tmp_path / "nx" / "mod.py").write_text("x = 1\n")
    assert not S._agent_made_edits(str(tmp_path), base)
    # A NEW untracked file is an edit, unless git ignores it (.gitignore = '*'
    # — the workspace-root stub shape that broke this check live).
    (tmp_path / "handoffs").mkdir()
    (tmp_path / "handoffs" / "H.md").write_text("x\n")
    assert S._agent_made_edits(str(tmp_path), base)  # untracked, not ignored


def test_agent_made_edits_blind_in_ignore_everything_repo(tmp_path):
    # The live break: a workspace stub repo with .gitignore = '*' inherits into
    # worktrees; new agent files are ignored, porcelain stays empty, HEAD is
    # unmoved — git simply cannot see the edits. This is WHY the harness's own
    # mutation counter had to become the primary signal.
    _repo(tmp_path)
    (tmp_path / ".gitignore").write_text("*\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "ignore-all"],
                   capture_output=True)
    (tmp_path / "handoffs").mkdir()
    (tmp_path / "handoffs" / "H.md").write_text("real work\n")
    assert subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain"],
                          capture_output=True, text=True).stdout == ""
    base = S._git_head(str(tmp_path))
    assert not S._agent_made_edits(str(tmp_path), base), (
        "documents the git blind spot: real edits, git sees nothing")


def test_agent_made_edits_fails_open_on_bad_tree():
    assert S._agent_made_edits(None, None)
    assert S._agent_made_edits("/nonexistent-tree-xyz", "abc")


def test_worktree_agent_editing_shared_tree_stays_done(tmp_path, monkeypatch):
    # 0.171.1 regression: with NX_SUBAGENT_WORKTREE=1 the outcome check used to
    # inspect ONLY the worktree; an agent that followed absolute shared-tree
    # paths (worktree empty, shared tree dirty) was falsely downgraded to
    # partial with "[No edits were found in the tree ...]". The check must be
    # satisfied by edits in EITHER tree.
    _repo(tmp_path)
    st.PROJECT_ROOT = str(tmp_path)
    st.PROJECT_ROOT_IS_GIT = True
    nx.NX_SUBAGENT_WRITE = 1
    nx.NX_SUBAGENT_WORKTREE = 1

    wt = tmp_path / "wt"
    wt.mkdir()
    _repo(wt)  # a pristine worktree checkout — the agent never touches it

    def editing_shared_tree(instruction, max_turns, tier="read", scope=None,
                            worktree=None, job_id=None, **_):
        (tmp_path / "nx" / "mod.py").write_text("x = 2  # edited\n")
        return "done, edited nx/mod.py"

    monkeypatch.setattr(S, "_run_sync_agent_body", editing_shared_tree)
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._ASYNC_AGENTS["job-w1"] = {"status": "running", "answer": None,
                                 "instruction": "implement it",
                                 "announced": False, "max_turns": 250,
                                 "tier": "implement", "turns": 0,
                                 "worktree": str(wt)}
    S._run_async_agent("job-w1", "implement it", 250, tier="implement",
                       worktree=str(wt))
    rec = S._ASYNC_AGENTS["job-w1"]
    assert rec["status"] == "done", rec["answer"]
    assert "No edits were found" not in rec["answer"]


def test_prose_only_downgrade_appends_hint(tmp_path, monkeypatch):
    _repo(tmp_path)
    st.PROJECT_ROOT = str(tmp_path)
    st.PROJECT_ROOT_IS_GIT = True
    nx.NX_SUBAGENT_WRITE = 1
    nx.NX_SUBAGENT_WORKTREE = 0
    monkeypatch.setattr(S, "_run_sync_agent_body",
                        lambda instruction, max_turns, tier="read", scope=None,
                        worktree=None, job_id=None, **_: "My plan: edit things")
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    S._ASYNC_AGENTS["job-p3"] = {"status": "running", "answer": None,
                                 "instruction": "implement it",
                                 "announced": False, "max_turns": 250,
                                 "tier": "write", "turns": 0}
    S._run_async_agent("job-p3", "implement it", 250, tier="write")
    rec = S._ASYNC_AGENTS["job-p3"]
    assert rec["status"] == "partial"
    assert "Re-delegate with the plan baked in" in rec["answer"]


# --- 0.108.x outcome fix: harness mutation counter is the primary signal ------

def _seed_job(job_id, tier="implement", worktree=None):
    S._ASYNC_AGENTS[job_id] = {"status": "running", "answer": None,
                               "instruction": "implement it",
                               "announced": False, "max_turns": 250,
                               "tier": tier, "turns": 0,
                               "worktree": worktree}


def test_mutations_counter_satisfies_outcome_in_ignore_everything_repo(
        tmp_path, monkeypatch):
    # THE SHAPE THAT BROKE: worktree in an ignore-everything repo, the body
    # makes no git-visible change, but the wrapper counted real mutations ->
    # status stays done and the "no edits" note is absent.
    import nx._subagent_tiers as T
    import nx._dispatch as D
    _repo(tmp_path)
    (tmp_path / ".gitignore").write_text("*\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "ignore-all"],
                   capture_output=True)
    st.PROJECT_ROOT = str(tmp_path)
    st.PROJECT_ROOT_IS_GIT = True
    nx.NX_SUBAGENT_WRITE = 1
    nx.NX_SUBAGENT_WORKTREE = 0

    wrote = []
    monkeypatch.setitem(D.DISPATCH, "write_file",
                        lambda **kw: (wrote.append(kw) or "ok"))

    def body_with_real_mutations(instruction, max_turns, tier="read",
                                 scope=None, worktree=None, job_id=None,
                                 stats_out=None, **_):
        # Honest counter path: the REAL _write_tier_wrapper, driving a stubbed
        # write_file body (the real one raises an approval prompt under
        # pytest). The wrapper does the counting under test.
        ctx = T._SubagentContext({}, write=True, quiet=True)
        T._SUBAGENT_TLS.ctx = ctx
        try:
            wrapped = T._write_tier_wrapper("write_file")
            result = wrapped(path=str(tmp_path / "handoffs" / "H.md"),
                             content="actual work\n")
            assert not result.startswith(("ERROR", "REFUSED")), result
        finally:
            T._SUBAGENT_TLS.ctx = None
        assert ctx.mutations == 1 and ctx.write_calls == 1
        if stats_out is not None:
            stats_out["mutations"] = ctx.mutations
            stats_out["write_calls"] = ctx.write_calls
        return "done: wrote handoffs/H.md (git cannot see it)"

    monkeypatch.setattr(S, "_run_sync_agent_body", body_with_real_mutations)
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    _seed_job("job-m1")
    S._run_async_agent("job-m1", "implement it", 250, tier="implement")
    rec = S._ASYNC_AGENTS["job-m1"]
    assert rec["status"] == "done", rec["answer"]
    assert "plan, not a completed change" not in rec["answer"]


def test_prose_only_with_zero_mutations_still_downgraded(tmp_path, monkeypatch):
    # 0.108.x behaviour survives: zero mutations, git-blind tree -> partial.
    _repo(tmp_path)
    (tmp_path / ".gitignore").write_text("*\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "ignore-all"],
                   capture_output=True)
    st.PROJECT_ROOT = str(tmp_path)
    st.PROJECT_ROOT_IS_GIT = True
    nx.NX_SUBAGENT_WRITE = 1
    nx.NX_SUBAGENT_WORKTREE = 0

    def prose_body(instruction, max_turns, tier="read", scope=None,
                   worktree=None, job_id=None, stats_out=None, **_):
        if stats_out is not None:
            stats_out["mutations"] = 0
            stats_out["write_calls"] = 0
        return "Here is my plan: 1. edit foo 2. edit bar"

    monkeypatch.setattr(S, "_run_sync_agent_body", prose_body)
    monkeypatch.setattr(S, "_write_agent_report", lambda *a, **k: "/tmp/r.md")
    _seed_job("job-m2")
    S._run_async_agent("job-m2", "implement it", 250, tier="implement")
    rec = S._ASYNC_AGENTS["job-m2"]
    assert rec["status"] == "partial", rec["answer"]
    assert "plan, not a completed change" in rec["answer"]


def test_mutation_tools_counter_unit(tmp_path, monkeypatch):
    # Unit coverage of the counter path: the real _write_tier_wrapper counts
    # mutations for edit tools only, and never on ERROR/REFUSED results.
    import nx._subagent_tiers as T
    import nx._dispatch as D
    ctx = T._SubagentContext({}, write=True, quiet=True)
    T._SUBAGENT_TLS.ctx = ctx
    sentinel = {"calls": 0}

    def fake_body(**kwargs):
        sentinel["calls"] += 1
        return "ok"

    for name, is_mut in (("write_file", True), ("edit_file", True),
                         ("multi_edit", True), ("run_tests", False)):
        before_mut, before_calls = ctx.mutations, ctx.write_calls
        monkeypatch.setitem(D.DISPATCH, name, fake_body)
        wrapped = T._write_tier_wrapper(name)
        wrapped(path=str(tmp_path / "f.py"))
        assert ctx.write_calls == before_calls + 1
        if is_mut:
            assert ctx.mutations == before_mut + 1, name
        else:
            assert ctx.mutations == before_mut, \
                f"{name} must not count as a mutation"

    def refusing_body(**kwargs):
        return "REFUSED: no"

    monkeypatch.setitem(D.DISPATCH, "write_file", refusing_body)
    T._write_tier_wrapper("write_file")(path=str(tmp_path / "f.py"))
    # refusals count in NEITHER counter (write_calls was already 4 from the
    # four successful loop calls above; the refusal added nothing)
    assert ctx.mutations == 3 and ctx.write_calls == 4
    T._SUBAGENT_TLS.ctx = None