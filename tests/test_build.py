#!/usr/bin/env python3
"""0.133.0 feature #2 — the spec-driven build pipeline (`/build`).

Offline: the sub-agent layer is stubbed the way the existing sub-agent tests
fake the model (monkeypatch `nx._subagent._run_sync_agent_body`), git is a real
tmp repo, and the main-model side call of the phase-4 inline fix is a stub
object. The fan-out and critique pins go one level UP the stack, at
`nx._subagent.spawn_agent_job` — the joinable handle `/build` drives (0.157.0).
The contract this file pins:

1. USER-TRIGGERED ONLY — `/build` is a slash command with no tool schema, so
   the always-on floor in tests/test_initial_context.py must not move.
2. PREFLIGHT REFUSALS (dirty tree, run already in flight, non-git root) leave
   no state: no branch, no run dir.
3. PHASE 0/5 — the work happens on `nx/build-<stamp>`; the starting branch is
   untouched, the feature branch is committed and left checked out.
4. THE GATE — a declined spec aborts: back on the starting branch, feature
   branch deleted, run dir removed.
5. MERGE — a package agent's work (committed in its worktree, or dirty) lands
   on the feature branch; a conflict re-runs the package exactly ONCE.
6. CRITIQUE LADDER — one-file findings are fixed inline, structural findings go
   to exactly one sub-agent, and there is at most ONE re-critique.
7. PACKAGE LIFECYCLE (0.185.1) — a package's worktree is removed once its merge
   landed (nothing else reaps `nx-wt-build-*`), the happy-path join is bounded by
   `NX_BUILD_JOIN_TIMEOUT`, and an `EXIT_STATE: BLOCKED|NEEDS_REVIEW` trailer
   fails the package instead of merging it as done — sequentially from the
   answer's tail, in parallel from `job.result()["exit_state"]` (0.186.1: the
   layer strips the trailer before join() returns it), and a conflict retry
   drops the superseded worktree instead of leaking it.

SEAM RULE (0.185.0): parallel-path tests (yolo + worktrees) patch
`nx._subagent.spawn_agent_job` (the `_solo_job` helper); sequential-path tests
patch `nx._subagent._run_sync_agent_body` (the `_stub_agents` helper) because
sequential phases now run the agent loop foreground on the calling thread.
`_FakeJob` must mirror the real `AgentJob` protocol (`is_done()` + `join()` +
`result()`; the real `done` is an Event attribute, not a method).
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")

import nx  # noqa: E402
import nx._state as st  # noqa: E402
from nx import _build as B  # noqa: E402


def _git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                       text=True)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def _git_ok(cwd, *args):
    rc, out, err = _git(cwd, *args)
    assert rc == 0, f"git {args} failed: {err}"
    return out


def _repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    _git_ok(repo, "init", "-q", "-b", "main")
    _git_ok(repo, "config", "user.email", "t@t")
    _git_ok(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".nx/\n")
    (repo / "nx").mkdir()
    (repo / "nx" / "mod.py").write_text("x = 1\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "base")
    return repo


def _sandbox(tmp_path, repo, monkeypatch):
    """Point nx's project state at the tmp repo and give the test a session
    home OUTSIDE it (a worktree nested in its own repo is refused)."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr(st, "PROJECT_ROOT", str(repo), raising=False)
    monkeypatch.setattr(nx, "SESSION_HOME", str(home), raising=False)
    monkeypatch.setattr(st, "SESSION_HOME", str(home), raising=False)
    monkeypatch.setattr(st, "PROJECT_ROOT_IS_GIT", True, raising=False)
    monkeypatch.setattr(st, "YOLO", False, raising=False)
    monkeypatch.setattr(nx, "NX_SUBAGENTS", True, raising=False)
    # 0.185.0: /build preflights the write tier (NX_SUBAGENT_WRITE), so the
    # sandbox opts in like the attended sessions /build is for.
    monkeypatch.setattr(nx, "NX_SUBAGENT_WRITE", 1, raising=False)
    return home


SPEC = """# Spec: add a helper

## Problem

No helper exists.

## Approach

Add one.

## Work packages

### alpha-helper

- Files: `nx/mod.py`
- Done means: the helper exists and tests pass
- Verify: `python -c "import nx.mod"`

### beta-doc

- Files: `README.md`
- Done means: the README mentions the helper
- Verify: `grep -q helper README.md`

## Acceptance criteria

- `nx/mod.py` defines the helper
- the README mentions it
"""


def _stub_agents(monkeypatch, calls, spec=SPEC, on_package=None):
    """Fake the sub-agent layer: the spec agent writes SPEC.md (where the
    instruction names it) and package agents edit their package's first file in
    the tree they were given. `calls` records every (kind, kwargs).

    Package answers end with the `EXIT_STATE: DONE` trailer the package prompt
    MANDATES (0.186.1): in parallel mode the REAL worker thread finalizes the
    ledger record, and `_extract_exit_state` marks a trailer-less implement-tier
    answer NEEDS_REVIEW heuristically — a stub without the trailer would model
    an agent that broke its own contract, and /build now (correctly) fails it."""

    def fake(instruction, max_turns, tier="read", scope=None, worktree=None,
             job_id=None, **_):
        low = instruction.lower()
        tree = worktree or str(st.PROJECT_ROOT)
        if "spec writer" in low or "spec file" in low:
            calls.append(("spec", {"scope": scope, "worktree": worktree}))
            import re
            m = re.search(r"(\S*SPEC\.md)", instruction)
            if m:
                path = m.group(1)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(spec)
            return "wrote the spec"
        if "work package" in low:
            calls.append(("package", {"scope": scope, "worktree": worktree,
                                      "instruction": instruction}))
            if on_package is not None:
                on_package(instruction, tree, calls)
                return "done\nEXIT_STATE: DONE\n"
            target = os.path.join(tree, "nx", "mod.py")
            with open(target, "a", encoding="utf-8") as f:
                f.write("# package edit\n")
            return "implemented\nEXIT_STATE: DONE\n"
        calls.append(("other", {"instruction": instruction, "worktree": worktree}))
        return "done"

    monkeypatch.setattr("nx._subagent._run_sync_agent_body", fake)
    return calls


def _confirm(monkeypatch, answer):
    monkeypatch.setattr(nx, "_confirm", lambda *a, **k: answer, raising=False)


class _FakeJob:
    """A stand-in for nx._subagent.AgentJob. A real handle needs a worker thread
    and a model, so the fan-out/join tests pin the SEQUENCE of joins instead:
    `join_timeouts` records every bounded/unbounded call, `joined` whether the
    handle was waited on at all, and `finished=False` models a package that
    outlives the abort wait."""

    def __init__(self, job_id="job", answer="done", finished=True,
                 exit_state=""):
        self.job_id = job_id
        self._answer = answer
        self.finished = finished
        self.exit_state = exit_state
        self.join_timeouts = []
        self.joined = False

    def is_done(self):
        return self.finished

    def join(self, timeout=None):
        self.joined = True
        self.join_timeouts.append(timeout)
        if timeout is None or self.finished:
            self.finished = True
            return self._answer
        return None

    def result(self):
        # The real handle snapshots the whole ledger record; /build's join
        # only reads exit_state, so that is all the stand-in carries.
        return {"exit_state": self.exit_state}


def _solo_job(monkeypatch, text):
    """Patch spawn_agent_job to hand out one handle whose join() returns `text`
    (the reviewer's full answer) and to record the spawn kwargs."""
    seen = []

    class _Job:
        def join(self, timeout=None):
            return text

    def fake(instruction, max_turns, tier="read", scope=None, *,
             worktree=None, announce=True):
        seen.append({"tier": tier, "announce": announce, "scope": scope,
                     "worktree": worktree, "max_turns": max_turns,
                     "instruction": instruction})
        return _Job()

    monkeypatch.setattr("nx._subagent.spawn_agent_job", fake)
    return seen


def _spy_worktree_removals(monkeypatch):
    """Watch `nx._worktree.remove_worktree` (which `/build` imports LAZILY inside
    the merge, so patching the module attribute is what the call actually sees)
    while still letting it do the removal. Returns the list of removed paths."""
    import nx._worktree as W

    real = W.remove_worktree
    removed = []

    def spy(path):
        removed.append(path)
        real(path)

    monkeypatch.setattr(W, "remove_worktree", spy)
    return removed


def _no_side_model(monkeypatch):
    """`st.client is None` makes the phase-4 inline fix return None — enough for
    every test that only needs the ladder's shape."""
    monkeypatch.setattr(st, "client", None, raising=False)


def _collect_output(capsys):
    return capsys.readouterr().out


# --- registration trio -------------------------------------------------------

def test_build_is_registered_everywhere():
    from nx._repl import _REPL_COMMANDS
    from nx._repl_settings_cmds import _HELP_COMMANDS, _cmd_build
    from nx._chatbox import SLASH_COMMANDS

    assert _REPL_COMMANDS["/build"] is _cmd_build
    assert "/build" in {c for c, _ in SLASH_COMMANDS}
    assert any(c.startswith("/build") for c, _ in _HELP_COMMANDS)


def test_build_adds_no_tool_schema():
    """`/build` is a slash command only: the model can never fire it, so the
    always-on tool floor is untouched (test_initial_context pins the budget)."""
    assert "build" not in {t["function"]["name"] for t in nx.TOOLS}


def test_cmd_build_without_an_issue_prints_usage(capsys):
    from nx._repl_settings_cmds import _cmd_build
    _cmd_build("/build", None)
    assert "usage: /build" in _collect_output(capsys)


def test_run_build_returns_the_report(capsys, tmp_path, monkeypatch):
    """The handler prints what run_build returns (the final report)."""
    from nx._repl_settings_cmds import _cmd_build
    from nx import _build as mod
    monkeypatch.setattr(mod, "run_build", lambda issue, state=None: "REPORT")
    _cmd_build("/build do the thing", None)
    assert "REPORT" in _collect_output(capsys)


# --- preflight ---------------------------------------------------------------

def test_preflight_refuses_a_dirty_tree(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    (repo / "nx" / "mod.py").write_text("x = 2\n")  # uncommitted
    out = B.run_build("do a thing")
    assert "refused" in out and "commit or stash first" in out
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1] == "main"
    assert not os.path.exists(B._build_root(str(repo)) + "/" + "no-such-run")
    # no run dir was created at all
    root = B._build_root(str(repo))
    assert not os.path.exists(root) or os.listdir(root) == []


def test_preflight_refuses_a_concurrent_run(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    path = B._active_path(str(repo))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "run_id": "build-x", "branch": "nx/build-x"},
                  f)
    out = B.run_build("do a thing")
    assert "already in progress" in out
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1] == "main"
    assert os.path.exists(path)  # the live record is kept


def test_preflight_clears_a_stale_run_record(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    path = B._active_path(str(repo))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"pid": 999999, "run_id": "build-dead"}, f)
    assert B._active_run(str(repo)) is None
    assert not os.path.exists(path)


def test_preflight_refuses_with_subagents_off(tmp_path, monkeypatch):
    """`/build` IS a sub-agent harness: with them disabled it must refuse up
    front rather than run a degraded pipeline"""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    monkeypatch.setattr(nx, "NX_SUBAGENTS", False)
    out = B.run_build("do a thing")
    assert "sub-agents are off" in out
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1] == "main"


def test_preflight_refuses_a_non_git_root(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(nx, "NX_SUBAGENT_WRITE", 1, raising=False)
    monkeypatch.setattr(st, "PROJECT_ROOT", str(plain), raising=False)
    out = B.run_build("do a thing")
    assert "not a git repository" in out


# --- abort at the gate -------------------------------------------------------

def test_declined_gate_cleans_up_and_returns_to_the_start_branch(
        tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    calls = _stub_agents(monkeypatch, [])
    _confirm(monkeypatch, False)
    out = B.run_build("do a thing")
    assert "aborted at the spec gate" in out
    # back on the starting branch …
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1] == "main"
    # … no feature branch survives …
    rc, branches, _ = _git(repo, "branch", "--list", "nx/build-*")
    assert branches == "", branches
    # … the run dir is removed …
    root = B._build_root(str(repo))
    assert not os.path.isdir(root) or not os.listdir(root)
    # … nothing was committed, and the spec agent did run.
    assert _git(repo, "status", "--porcelain")[1] == ""
    assert len(_git(repo, "log", "--oneline")[1].splitlines()) == 1
    assert [c[0] for c in calls] == ["spec"]


def test_spec_md_is_written_and_printed_before_the_gate(
        tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    seen = {}

    def fake_confirm(action, preview=None):
        seen["action"] = action
        seen["preview"] = preview
        return False

    monkeypatch.setattr(nx, "_confirm", fake_confirm, raising=False)
    _stub_agents(monkeypatch, [])
    out = B.run_build("do a thing")
    assert "### alpha-helper" in seen["preview"]
    assert "## Work packages" in seen["preview"]
    assert "aborted at the spec gate" in out
    assert "spec gate" in out


# --- the happy path: branch, packages, commit --------------------------------

def test_happy_path_branches_packages_and_commits(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("base\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "readme")
    _sandbox(tmp_path, repo, monkeypatch)
    _no_side_model(monkeypatch)
    calls = _stub_agents(monkeypatch, [])
    _confirm(monkeypatch, True)
    out = B.run_build("add a helper\nsecond line of the issue")

    assert "nx/build-" in out
    # the feature branch is checked out and committed
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1]
    assert branch.startswith("nx/build-")
    assert _git(repo, "status", "--porcelain")[1] == ""
    # main never moved: the package commits live only on the feature branch
    assert _git(repo, "rev-parse", "main")[1] != _git(repo, "rev-parse", "HEAD")[1]
    assert len(_git(repo, "log", "--oneline", "main..HEAD")[1].splitlines()) >= 2
    # both packages ran, each with its own scope
    scopes = [c[1].get("scope") for c in calls if c[0] == "package"]
    assert len(scopes) == 2
    assert ["nx/mod.py"] in scopes and ["README.md"] in scopes
    # the packages' edits are on the branch
    blob = _git_ok(repo, "show", "HEAD:nx/mod.py")
    assert "package edit" in blob
    assert "2/2 done" in out
    assert "Nothing was pushed" in out


def test_sequential_package_agents_run_foreground(tmp_path, monkeypatch, capsys):
    """0.185.0: in sequential (attended) mode the package agents are driven
    through the foreground seam (`_run_sync_agent_body`) — a normal answer is
    collected, the report is written and the work lands. This pins the seam
    being ACTUALLY driven, not just not-refused: `_stub_agents` patches it, so
    an answer from the package fake proves the call went through it."""
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("base\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "readme")
    _sandbox(tmp_path, repo, monkeypatch)
    _no_side_model(monkeypatch)
    calls = _stub_agents(monkeypatch, [])
    _confirm(monkeypatch, True)
    out = B.run_build("add a helper")
    assert not out.startswith("/build aborted"), out
    assert "package" in [c[0] for c in calls], calls  # the foreground seam ran
    report = [os.path.join(r, f) for r, _, fs in
              os.walk(os.path.join(str(repo), ".nx", "build"))
              for f in fs if f == "alpha-helper.md"]
    assert report and "implemented" in open(report[0]).read()


def test_parallel_packages_land_in_their_own_worktrees(tmp_path, monkeypatch):
    """Yolo + worktree isolation: each package agent gets its own checkout, the
    orchestrator merges its branch back onto the feature branch, and THEN removes
    the checkout (0.185.1 — `sweep_stale_worktrees` only reaps `nx-wt-agent-*`,
    so a build tree nobody cleaned would leak forever)."""
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("base\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "readme")
    _sandbox(tmp_path, repo, monkeypatch)
    monkeypatch.setattr(st, "YOLO", True, raising=False)
    _no_side_model(monkeypatch)
    _confirm(monkeypatch, True)
    calls = _stub_agents(monkeypatch, [])
    removed = _spy_worktree_removals(monkeypatch)
    B.run_build("add a helper")

    trees = [c[1].get("worktree") for c in calls if c[0] == "package"]
    assert all(trees) and len(set(trees)) == 2
    assert _git(repo, "status", "--porcelain")[1] == ""
    assert "package edit" in _git_ok(repo, "show", "HEAD:nx/mod.py")
    # every package's tree was removed after its merge landed
    assert sorted(removed) == sorted(trees), (removed, trees)
    for t in trees:
        assert not os.path.isdir(t), t
        # … and the removal went through the dirty-safe path, so nothing that
        # could not be removed was destroyed: no `<tree>-dirty` rename-aside.
        assert not os.path.isdir(t + "-dirty")
    # the repo's worktree registry has no build trees left registered
    assert "nx-wt-build" not in _git_ok(repo, "worktree", "list")


# --- merge orchestration -----------------------------------------------------

def _pkg(name="alpha", paths=None, wt=None, base=None):
    p = B._BuildPackage(name, paths or ["nx/mod.py"], "")
    p.worktree = wt
    p.base_head = base
    return p


def test_merge_package_lands_a_dirty_worktree(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    home = _sandbox(tmp_path, repo, monkeypatch)
    # a worktree the agent left dirty (uncommitted edit)
    wt = str(home / "wt")
    _git_ok(repo, "worktree", "add", "--detach", wt, "HEAD")
    with open(os.path.join(wt, "nx", "mod.py"), "a", encoding="utf-8") as f:
        f.write("# dirty work\n")
    run = B._BuildRun(str(repo), "issue", False, False, True)
    run.start_branch = "main"
    pkg = _pkg(wt=wt, base=_git_ok(wt, "rev-parse", "HEAD"))
    run.packages = [pkg]
    B._merge_package(run, pkg)
    assert pkg.status == "done"
    assert "# dirty work" in _git_ok(repo, "show", "HEAD:nx/mod.py")


def test_merge_package_merges_worktree_commits(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    home = _sandbox(tmp_path, repo, monkeypatch)
    removed = _spy_worktree_removals(monkeypatch)
    wt = str(home / "wt")
    _git_ok(repo, "worktree", "add", "--detach", wt, "HEAD")
    with open(os.path.join(wt, "nx", "mod.py"), "a", encoding="utf-8") as f:
        f.write("# committed work\n")
    _git_ok(wt, "add", "-A")
    _git_ok(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "pkg")
    run = B._BuildRun(str(repo), "issue", False, False, True)
    run.start_branch = "main"
    pkg = _pkg(wt=wt, base=_git_ok(repo, "rev-parse", "HEAD"))
    run.packages = [pkg]
    B._merge_package(run, pkg)
    assert pkg.status == "done"
    assert "# committed work" in _git_ok(repo, "show", "HEAD:nx/mod.py")
    # 0.185.1: a landed package's tree is removed — nothing else reaps it
    assert removed == [wt]
    assert not os.path.isdir(wt)


def test_merge_package_keeps_a_worktree_it_did_not_land(tmp_path, monkeypatch):
    """Cleanup happens where a merge attempt CONCLUDED. A tree whose agent left
    nothing is a failure the user may still want to read, so it is left alone."""
    repo = _repo(tmp_path)
    home = _sandbox(tmp_path, repo, monkeypatch)
    removed = _spy_worktree_removals(monkeypatch)
    wt = str(home / "wt")
    _git_ok(repo, "worktree", "add", "--detach", wt, "HEAD")
    run = B._BuildRun(str(repo), "issue", False, False, True)
    run.start_branch = "main"
    pkg = _pkg(wt=wt, base=_git_ok(wt, "rev-parse", "HEAD"))
    run.packages = [pkg]
    B._merge_package(run, pkg)
    assert pkg.status == "failed" and "no changes" in pkg.note
    assert removed == []
    assert os.path.isdir(wt)


def test_merge_conflict_retries_once_then_stops(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    home = _sandbox(tmp_path, repo, monkeypatch)
    removed = _spy_worktree_removals(monkeypatch)
    wt = str(home / "wt")
    _git_ok(repo, "worktree", "add", "--detach", wt, "HEAD")
    # both sides change the same line → a real merge conflict
    with open(os.path.join(wt, "nx", "mod.py"), "w", encoding="utf-8") as f:
        f.write("x = 'worktree'\n")
    _git_ok(wt, "add", "-A")
    _git_ok(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "pkg")
    with open(os.path.join(repo, "nx", "mod.py"), "w", encoding="utf-8") as f:
        f.write("x = 'feature'\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "feature")
    run = B._BuildRun(str(repo), "issue", False, False, True)
    run.start_branch = "main"
    pkg = _pkg(wt=wt, base=_git_ok(repo, "rev-parse", "HEAD~1"))
    run.packages = [pkg]
    seen = []
    monkeypatch.setattr(B, "_run_agent",
                        lambda run_, instruction, **kw: seen.append(instruction))
    B._merge_package(run, pkg)
    assert pkg.retries == 1
    assert len(seen) == 1 and "conflicted" in seen[0]
    # the retry's agent left nothing → the package is failed, the branch unsullied
    assert pkg.status == "failed"
    # 0.186.1: the superseded FIRST worktree is dropped before the retry's is
    # created (remove_worktree rename-asides anything dirty, so nothing is
    # lost) — the conflict retry no longer leaks one tree per retried package.
    assert removed == [wt]
    assert _git(repo, "status", "--porcelain")[1] == ""
    assert _git(repo, "rev-parse", "--verify", "MERGE_HEAD")[0] != 0


def test_retry_package_refuses_a_second_retry(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, True)
    pkg = _pkg()
    pkg.retries = 1
    monkeypatch.setattr(B, "_run_agent",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    B._retry_package(run, pkg, "conflict")
    assert pkg.status == "failed" and pkg.retries == 2


# --- the critique ladder -----------------------------------------------------

def test_finding_classification():
    assert B._finding_is_simple("major — `nx/_turn.py:12` — the loop exits early")
    assert not B._finding_is_simple(
        "major — `nx/_turn.py:12` and `nx/_subagent.py:90` — retry design is wrong")
    assert not B._finding_is_simple(
        "critical — `nx/_turn.py:12` — this refactor breaks the design")


def test_parse_findings_and_all_clear():
    assert B._parse_findings("No findings above the floor.\nchecked: x") == []
    got = B._parse_findings("minor — `a.py:1` — thing\nnoise line\n"
                            "**major** — `b.py:2` — other")
    assert len(got) == 2


def test_ladder_simple_finding_is_inline_structural_is_an_agent(
        tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    simple = "major — `nx/mod.py:1` — x should be 2 — set it to 2"
    structural = ("major — `nx/mod.py:1` `nx/other.py:2` — the interface between "
                  "these modules is wrong — redesign it")

    monkeypatch.setattr(B, "_ask_main_model",
                        lambda run_, finding, before="": {"path": "nx/mod.py",
                                                          "content": "x = 2\n"})
    agent_calls = []
    monkeypatch.setattr(B, "_run_agent",
                        lambda run_, instruction, **kw:
                        agent_calls.append(kw.get("scope"))
                        or (repo / "nx" / "other.py").write_text("# fixed\n"))
    monkeypatch.setattr(B, "_phase_critique", lambda run_: [])
    remaining = B._phase_fix(run, [simple, structural])
    assert remaining == []
    assert (repo / "nx" / "mod.py").read_text() == "x = 2\n"
    assert agent_calls == [["nx/mod.py", "nx/other.py"]]
    # both fixes were committed on the branch
    assert _git(repo, "status", "--porcelain")[1] == ""
    assert _git(repo, "log", "--oneline", "-2")[1].count("critique fix") == 2


def test_inline_fix_refuses_a_path_outside_the_repo(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    monkeypatch.setattr(B, "_ask_main_model",
                        lambda run_, finding, before="": {"path": "../escape.py",
                                                          "content": "boom\n"})
    assert B._inline_fix(run, "minor — `x.py:1` — nope") is False


def test_fix_failure_stops_without_a_re_critique(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    rounds = []
    monkeypatch.setattr(B, "_inline_fix", lambda run_, f: False)
    monkeypatch.setattr(B, "_phase_critique",
                        lambda run_: rounds.append(1) or [])
    remaining = B._phase_fix(run, ["major — `a.py:1` — broke"])
    assert remaining == ["major — `a.py:1` — broke"]
    assert rounds == []  # a fix that did not land is reported, not re-reviewed


def test_phase_critique_caps_at_one_re_critique(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    seen = _solo_job(monkeypatch, "major — `nx/mod.py:1` — still broken")
    monkeypatch.setattr(B, "_inline_fix", lambda run_, f: True)
    remaining = B._phase_fix(run, B._phase_critique(run))
    assert run.critique_rounds == 2          # phase 3 + exactly one re-critique
    assert len(seen) == 2
    # the reviewer runs as a joinable, UNANNOUNCED job on the critique tier: the
    # pipeline joins it itself and must not leave a [Runtime note] behind
    assert all(s["tier"] == "critique" and s["announce"] is False for s in seen)
    assert "acceptance criteria" in seen[0]["instruction"]  # focus = the criteria
    assert "[CRITIQUE MODE]" in seen[0]["instruction"]
    assert "Severity floor: major" in seen[0]["instruction"]
    assert remaining == ["major — `nx/mod.py:1` — still broken"]
    # a third round is refused
    assert B._phase_critique(run) == []
    assert len(seen) == 2


def test_critique_findings_past_the_lean_head_are_parsed(tmp_path, monkeypatch):
    """The bug this pins (0.157.0): `critique(async_=False)` returns
    _lean_result's 600-char HEAD, so a finding past the head never reached
    _parse_findings. The job handle's join() returns the reviewer's COMPLETE
    answer, so the late finding is seen — and the run dir keeps the full text."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    head_finding = "major — `nx/mod.py:1` — the helper is never called"
    late_finding = "critical — `nx/_turn.py:42` — the loop never exits"
    full = (head_finding + "\n" + ("padding context line\n" * 40) +
            late_finding + "\n")
    assert late_finding not in full[:600]    # beyond any lean head
    _solo_job(monkeypatch, full)
    findings = B._phase_critique(run)
    assert findings == [head_finding, late_finding]
    assert run.critique_texts[-1] == full
    with open(os.path.join(run.run_dir, "critique-1.md"), encoding="utf-8") as f:
        assert late_finding in f.read()


def test_build_critique_instruction_matches_the_critique_tool(
        tmp_path, monkeypatch):
    """`/build` rebuilds the reviewer instruction instead of calling the
    `critique` tool (whose answer comes back through _lean_result's head), so
    this pins the rebuilt text against the tool's own composition — the mode
    line, the severity floor, the focus and the read scope must not drift."""
    import nx._subagent as S

    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    run.branch = "nx/build-x"
    paths = "nx/mod.py README.md"
    seen = {}
    monkeypatch.setattr(S, "spawn_agent",
                        lambda instruction, **kw:
                        seen.setdefault("i", instruction) or "x")
    S.critique(B._critique_focus(run), paths=paths)
    assert seen["i"] == B._critique_instruction(run, paths)


def test_critique_is_skipped_without_subagents(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    monkeypatch.setattr(nx, "NX_SUBAGENTS", False)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    assert B._phase_critique(run) == []
    assert run.critique_rounds == 0


def test_acceptance_criteria_parsing():
    got = B._acceptance_criteria(SPEC)
    assert got == ["`nx/mod.py` defines the helper", "the README mentions it"]


def test_merge_package_commits_a_shared_tree_edit(tmp_path, monkeypatch):
    """No worktree (isolation off): the agent edited the feature branch's own
    working tree, and the orchestrator commits it there."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.start_branch = "main"
    pkg = _pkg()
    run.packages = [pkg]
    (repo / "nx" / "mod.py").write_text("x = 99\n")
    B._merge_package(run, pkg)
    assert pkg.status == "done"
    assert _git(repo, "status", "--porcelain")[1] == ""
    assert "x = 99" in _git_ok(repo, "show", "HEAD:nx/mod.py")


def test_run_packages_fans_out_jobs_only_when_parallel(tmp_path, monkeypatch):
    """Sequential packages still run on the parent thread; parallel mode starts
    ONE joinable job per package and joins every one of them. The hand-rolled
    threads are gone (0.157.0): the handles come from the sub-agent layer, so
    the abort path can bound its wait and /tabs can see the packages."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    monkeypatch.setattr(B, "_package_agent", lambda run_, pkg: None)
    monkeypatch.setattr(B, "_merge_packages", lambda run_: None)

    def boom(*a, **k):
        raise AssertionError("no sub-agent jobs in sequential mode")

    monkeypatch.setattr(B, "_start_package_job", boom)
    seq = B._BuildRun(str(repo), "issue", False, False, True)
    seq.packages = [_pkg("a"), _pkg("b")]
    B._run_packages(seq)  # parallel=False: sequential, no jobs at all
    assert seq.jobs == []

    spawned = []

    def fake_start(run_, pkg):
        job = _FakeJob(f"job-{pkg.name}")
        spawned.append(job)
        return job

    monkeypatch.setattr(B, "_start_package_job", fake_start)
    par = B._BuildRun(str(repo), "issue", False, True, True)
    par.packages = [_pkg("a"), _pkg("b")]
    B._run_packages(par)
    assert len(spawned) == 2
    assert [p.name for p, _ in par.jobs] == ["a", "b"]
    assert all(j.joined for j in spawned)          # every handle was joined
    assert all(p.answer == "done" for p in par.packages)


def test_run_packages_bounds_the_happy_path_join(tmp_path, monkeypatch):
    """0.185.1: the happy-path join was `job.join()` with no timeout, so one
    wedged worker hung the REPL forever. Each package now gets
    `NX_BUILD_JOIN_TIMEOUT` seconds of its own; past the deadline it is failed
    with a note that names the timeout and says where its work is, the answer is
    left uncollected, and the NEXT package is still read. `NX_BUILD_JOIN_TIMEOUT=0`
    makes the deadline already-passed, so the test costs no wall time."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    monkeypatch.setenv("NX_BUILD_JOIN_TIMEOUT", "0")
    monkeypatch.setattr(B, "_merge_packages", lambda run_: None)

    wedged = _FakeJob("wedged", finished=False)
    late = _FakeJob("late", answer="implemented", finished=True)
    handles = [wedged, late]

    def fake_start(run_, pkg):
        return handles.pop(0)

    monkeypatch.setattr(B, "_start_package_job", fake_start)
    run = B._BuildRun(str(repo), "issue", False, True, True)
    run.run_dir = str(tmp_path / "run")
    run.packages = [_pkg("wedged"), _pkg("late")]
    B._run_packages(run)

    w, l = run.packages
    assert w.status == "failed"
    assert "NX_BUILD_JOIN_TIMEOUT" in w.note and "worktree" in w.note
    assert w.answer == ""  # uncollected, exactly the `answer is None` shape
    # bounded, never unbounded — and the wedged one got a real wait attempt
    assert wedged.join_timeouts and all(t is not None for t in wedged.join_timeouts)
    # the wedged package did not eat the run: the next answer is still collected
    assert l.answer == "implemented"


def test_run_packages_honors_exit_state_from_the_job_result(tmp_path, monkeypatch):
    """0.186.1: in parallel mode the sub-agent layer strips the `EXIT_STATE:`
    trailer from the answer before join() returns it, so the answer-tail scan
    in `_collect_package` cannot see it — the ledger's `exit_state` (surfaced
    via `job.result()`) is the parallel-mode source of truth. BLOCKED fails
    the package with a note that names it; DONE leaves it untouched."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    monkeypatch.setattr(B, "_merge_packages", lambda run_: None)

    blocked = _FakeJob("blocked", answer="could not land it", exit_state="BLOCKED")
    done = _FakeJob("done", answer="implemented", exit_state="DONE")
    handles = [blocked, done]

    def fake_start(run_, pkg):
        return handles.pop(0)

    monkeypatch.setattr(B, "_start_package_job", fake_start)
    run = B._BuildRun(str(repo), "issue", False, True, True)
    run.run_dir = str(tmp_path / "run")
    run.packages = [_pkg("blocked"), _pkg("done")]
    B._run_packages(run)

    b, d = run.packages
    assert b.status == "failed" and b.note == "agent reported BLOCKED"
    assert b.exit_state == "BLOCKED"
    assert d.status == "pending" and d.note == "" and d.exit_state == "DONE"
    # the failure must be reflected in the report file, not just the object
    report = open(os.path.join(run.run_dir, "packages", "blocked.md"),
                  encoding="utf-8").read()
    assert "- status: failed" in report
    assert "- exit_state: BLOCKED" in report


def test_join_package_threads_is_bounded_and_collects_finishers(
        tmp_path, monkeypatch):
    """The abort path: each handle gets a BOUNDED join, a job that outlived the
    wait is named in the notes (its work stays in its worktree), and a job that
    finished during the wait still gets its answer + report file collected."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, True, True)
    run.run_dir = str(tmp_path / "run")
    fast, slow = _pkg("fast"), _pkg("slow")
    jf = _FakeJob("fast", answer="implemented")
    js = _FakeJob("slow", finished=False)
    run.jobs = [(fast, jf), (slow, js)]
    B._join_package_threads(run, timeout=0.01)
    assert jf.join_timeouts == [0]           # already done: read, do not wait
    assert fast.answer == "implemented"
    assert os.path.exists(os.path.join(run.run_dir, "packages", "fast.md"))
    assert js.join_timeouts == [0.01]        # bounded, never unbounded
    assert slow.answer == "" and slow.status == "pending"
    assert any("slow is still running" in n for n in run.notes)


# --- spec parsing ------------------------------------------------------------

def test_spec_scope_is_repo_relative_or_disabled(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    # gitignored .nx (the repo's own .gitignore) → the scope is repo-relative
    assert B._spec_scope(run) == [".nx/build/" + run.run_id + "/SPEC.md"]
    # a run dir outside the repo cannot be named by a repo-relative glob
    run.run_dir = str(tmp_path / "elsewhere")
    run.spec_path = os.path.join(run.run_dir, "SPEC.md")
    assert B._spec_scope(run) is None


def test_parse_spec_reads_packages():
    run = B._BuildRun("/tmp/x", "issue", False, False, False)
    run.spec = SPEC
    pkgs = B._parse_spec(run)
    assert [p.name for p in pkgs] == ["alpha-helper", "beta-doc"]
    assert pkgs[0].paths == ["nx/mod.py"]
    assert "import nx.mod" in pkgs[0].verify


def test_parse_spec_degrades_to_one_package():
    run = B._BuildRun("/tmp/x", "issue", False, False, False)
    run.spec = "Do the thing in `nx/mod.py` and `tests/test_mod.py`."
    pkgs = B._parse_spec(run)
    assert len(pkgs) == 1
    assert pkgs[0].paths == ["nx/mod.py", "tests/test_mod.py"]


# --- EXIT_STATE in the package report (0.185.1) ------------------------------

def _answer(trailer):
    return ("files changed: nx/mod.py\nverify: ok\n"
            + (f"EXIT_STATE: {trailer}\n" if trailer else ""))


def test_collect_package_honors_the_exit_state_trailer():
    run = B._BuildRun("/nonexistent", "issue", False, False, False)
    run.run_dir = "/nonexistent/run"  # report writes are best-effort

    blocked = _pkg("a")
    B._collect_package(run, blocked, _answer("BLOCKED"))
    assert blocked.status == "failed" and blocked.note == "agent reported BLOCKED"
    assert blocked.exit_state == "BLOCKED"

    review = _pkg("b")
    B._collect_package(run, review, _answer("needs_review"))  # case-insensitive
    assert review.status == "failed" and review.note == "agent reported needs_review"

    # DONE / DONE_WITH_DEVIATIONS / an unknown future state / no trailer: the
    # behavior is unchanged, but the state is still recorded for the report.
    for trailer, want in (("DONE", "DONE"),
                          ("DONE_WITH_DEVIATIONS", "DONE_WITH_DEVIATIONS"),
                          ("SOMETHING_NEW", "SOMETHING_NEW"),
                          ("", "")):
        p = _pkg("c")
        B._collect_package(run, p, _answer(trailer))
        assert p.status == "pending", trailer
        assert p.note == "" and p.exit_state == want, trailer


def test_exit_state_blocked_fails_the_sequential_package(tmp_path, monkeypatch,
                                                         capsys):
    """The bug this pins: the package system prompt MANDATES an `EXIT_STATE:`
    trailer, but /build never read it — a package whose agent said BLOCKED
    merged as `done`. Sequential seam (0.185.0): the foreground call returns the
    agent's raw answer, trailer included."""
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("base\n")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "readme")
    _sandbox(tmp_path, repo, monkeypatch)
    _no_side_model(monkeypatch)
    _confirm(monkeypatch, True)

    def fake(instruction, max_turns, tier="read", scope=None, worktree=None,
             job_id=None, **_):
        low = instruction.lower()
        tree = worktree or str(st.PROJECT_ROOT)
        if "spec writer" in low or "spec file" in low:
            import re
            m = re.search(r"(\S*SPEC\.md)", instruction)
            if m:
                os.makedirs(os.path.dirname(m.group(1)), exist_ok=True)
                with open(m.group(1), "w", encoding="utf-8") as f:
                    f.write(SPEC)
            return "wrote the spec"
        if "work package" in low:
            with open(os.path.join(tree, "nx", "mod.py"), "a",
                      encoding="utf-8") as f:
                f.write("# package edit\n")
            # alpha refuses, beta finishes normally (no trailer at all).
            return _answer("BLOCKED") if "alpha" in instruction else "implemented"
        return "done"

    monkeypatch.setattr("nx._subagent._run_sync_agent_body", fake)
    out = B.run_build("add a helper")
    assert "1/2 done" in out, out
    assert "agent reported BLOCKED" in out
    reports = {}
    for r, _, fs in os.walk(os.path.join(str(repo), ".nx", "build")):
        for f in fs:
            if f.endswith(".md") and f != "SPEC.md":
                reports[f] = open(os.path.join(r, f)).read()
    assert "- exit_state: (none reported)" in reports["beta-doc.md"]


# --- abort safety ------------------------------------------------------------

def test_keyboard_interrupt_aborts_cleanly(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    _confirm(monkeypatch, True)
    _stub_agents(monkeypatch, [])
    monkeypatch.setattr(B, "_run_packages",
                        lambda run: (_ for _ in ()).throw(KeyboardInterrupt()))
    out = B.run_build("do a thing")
    assert "interrupted" in out and "ABORTED.md" in out
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD")[1] == "main"
    # the run dir survives with its abort note
    root = B._build_root(str(repo))
    runs = [d for d in os.listdir(root) if d.startswith("build-")]
    assert runs and os.path.exists(os.path.join(root, runs[0], "ABORTED.md"))


# --- _ask_main_model via the shared side call (0.156.3) ----------------------

class _SideResp:
    def __init__(self, text):
        import types as _t
        self.choices = [_t.SimpleNamespace(
            message=_t.SimpleNamespace(content=text))]

    def model_dump(self):
        return {}


class _SideClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    class _Chat:
        def __init__(self, outer):
            self._outer = outer

        class _Completions:
            def __init__(self, outer):
                self._outer = outer

            def create(self, **kw):
                self._outer.calls.append(dict(kw))
                item = self._outer.replies.pop(0)
                if isinstance(item, Exception):
                    raise item
                return _SideResp(item)

        @property
        def completions(self):
            return self._Completions(self._outer)

    @property
    def chat(self):
        return self._Chat(self)


def _ask(monkeypatch, replies):
    monkeypatch.setattr(st, "ACTIVE", None, raising=False)
    monkeypatch.setattr(st, "MODEL", "test-model", raising=False)
    c = _SideClient(replies)
    monkeypatch.setattr(st, "client", c, raising=False)
    run = B._BuildRun("/nonexistent", "issue", False, False, False)
    run.spec = "SPEC BODY"
    return c, run


def test_ask_main_model_accepts_prose_wrapped_json(monkeypatch):
    # brace-slice tolerance is load-bearing: the fix model answers in prose
    c, run = _ask(monkeypatch, ['Sure:\n{"path": "nx/mod.py", "content": "x = 2"}\nDone!'])
    obj = B._ask_main_model(run, "a finding")
    assert obj == {"path": "nx/mod.py", "content": "x = 2"}
    call = c.calls[0]
    assert call["stream"] is False
    assert call["timeout"] == 120
    assert "a finding" in call["messages"][1]["content"]
    assert "SPEC BODY" in call["messages"][1]["content"]


def test_ask_main_model_failure_is_none_with_note(monkeypatch):
    c, run = _ask(monkeypatch, [RuntimeError("boom")])
    assert B._ask_main_model(run, "a finding") is None
    assert any("inline fix" in n for n in run.notes)


def test_ask_main_model_non_json_is_none(monkeypatch):
    _ask(monkeypatch, ["I cannot help with that."])
    run = B._BuildRun("/nonexistent", "issue", False, False, False)
    assert B._ask_main_model(run, "a finding") is None


def test_ask_main_model_no_source_is_none(monkeypatch):
    monkeypatch.setattr(st, "client", None, raising=False)
    run = B._BuildRun("/nonexistent", "issue", False, False, False)
    assert B._ask_main_model(run, "a finding") is None


# --- 0.186.0 inline-fix guard rails ------------------------------------------

def _fix_run(tmp_path, monkeypatch, file_body="x = 1\n"):
    """A one-file finding against nx/mod.py, with the side-call stubbed to
    return `content` for the path the finding names."""
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    (repo / "nx" / "mod.py").write_text(file_body)
    _git_ok(repo, "add", "-A")  # content differs from the committed base unless
    # file_body == "x = 1\n"; amend so the tree is always clean afterward.
    _git_ok(repo, "commit", "--amend", "-qm", "base2")
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    seen = {}

    def fake(run_, finding, before=""):
        seen["payload_before"] = before
        return fake.answer

    fake.answer = {"path": "nx/mod.py", "content": "x = 2\n"}
    monkeypatch.setattr(B, "_ask_main_model", fake)
    finding = "major — `nx/mod.py:1` — x should be 2 — set it to 2"
    return repo, run, fake, finding, seen


def test_inline_fix_sends_the_current_file_contents(tmp_path, monkeypatch):
    repo, run, fake, finding, seen = _fix_run(tmp_path, monkeypatch)
    assert B._inline_fix(run, finding) is True
    assert seen["payload_before"] == "x = 1\n"


def test_inline_fix_refuses_a_shrunken_file(tmp_path, monkeypatch, capsys):
    repo, run, fake, finding, seen = _fix_run(tmp_path, monkeypatch)
    # make `before` non-empty and big enough that 6 chars is a >40% shrink
    big = "x = 1\n" + "# pad line\n" * 20
    (repo / "nx" / "mod.py").write_text(big)
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "big")
    run.notes.clear()
    fake.answer = {"path": "nx/mod.py", "content": "x = 2\n"}
    assert B._inline_fix(run, finding) is False
    assert (repo / "nx" / "mod.py").read_text() == big  # untouched
    assert any("shrank the file" in n for n in run.notes)


def test_inline_fix_refuses_a_file_that_is_too_large(tmp_path, monkeypatch):
    repo, run, fake, finding, seen = _fix_run(
        tmp_path, monkeypatch, file_body="x = 1\n# " + "p" * 20100 + "\n")
    assert B._inline_fix(run, finding) is False
    assert any("too large" in n for n in run.notes)


def test_inline_fix_refuses_when_the_file_changed_during_the_call(
        tmp_path, monkeypatch):
    """The clobber guard: the fake model call rewrites the file on disk, so the
    post-call re-read no longer matches the `before` baseline."""
    repo, run, fake, finding, seen = _fix_run(tmp_path, monkeypatch)
    fake.answer = {"path": "nx/mod.py", "content": "x = 2\n"}

    def clobbering_model(run_, finding, before=""):
        (repo / "nx" / "mod.py").write_text("x = 'clobbered'\n")
        return fake.answer

    monkeypatch.setattr(B, "_ask_main_model", clobbering_model)
    assert B._inline_fix(run, finding) is False
    assert (repo / "nx" / "mod.py").read_text() == "x = 'clobbered'\n"
    assert any("changed on disk" in n for n in run.notes)


def test_inline_fix_reverts_when_the_answer_does_not_compile(
        tmp_path, monkeypatch):
    repo, run, fake, finding, seen = _fix_run(tmp_path, monkeypatch)
    fake.answer = {"path": "nx/mod.py", "content": "x = (\n"}
    assert B._inline_fix(run, finding) is False
    assert (repo / "nx" / "mod.py").read_text() == "x = 1\n"
    assert any("did not compile" in n for n in run.notes)


def test_structural_fix_is_honest_about_no_changes(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    run = B._BuildRun(str(repo), "issue", False, False, False)
    run.spec = SPEC
    monkeypatch.setattr(B, "_run_agent", lambda *a, **k: "files changed: none")
    assert B._structural_fix(
        run, "major — `nx/mod.py:1` `nx/other.py:2` — redesign it") is False
    assert any("landed no changes" in n for n in run.notes)


def test_run_build_caps_the_issue(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _sandbox(tmp_path, repo, monkeypatch)
    _confirm(monkeypatch, False)  # abort at the gate is enough
    seen_instructions = []

    def fake(instruction, max_turns, tier="read", scope=None, worktree=None,
             job_id=None, **_):
        low = instruction.lower()
        if "spec file" in low:
            seen_instructions.append(instruction)
        return "done"

    monkeypatch.setattr("nx._subagent._run_sync_agent_body", fake)
    long_issue = "x" * 5000
    out = B.run_build(long_issue)
    assert "aborted at the spec gate" in out
    # the spec instruction was built from the CAPPED issue: it still contains
    # the issue text but not past the 4000-char cap.
    assert seen_instructions, "the spec agent never saw the issue"
    assert "x" * 100 in seen_instructions[0]
    assert "x" * 4001 not in seen_instructions[0]
