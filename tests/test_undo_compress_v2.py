"""2.2 + 2.4 (0.47.0): undo correctness/durability and compression v2.

2.2 — undo:
  - one approved tool call pushes exactly ONE checkpoint (the dispatcher's
    push_if_absent dedups against body-pushed delete_file checkpoints);
  - delete_file's "changed during approval" guard now compares against a
    PRE-approval mtime, so it can actually fire;
  - sed_edit pushes no checkpoint when its staleness abort fires;
  - the stack persists to <NX_HOME>/undo.json (0600) and survives a reload;
  - a restore that fails on every file keeps the entry pending.

2.4 — compression v2:
  - a summary turn is reused append-only: byte-identical prefix, one digest
    message, never re-summarized;
  - NX_COMPRESS_KEEP_TOKENS sizes the kept tail by tokens, not message count;
  - the fold's tool results are spilled to disk before summarizing;
  - NX_COMPRESS_SOURCE/MODEL route the fold call; the summary answer is
    bounded by max_tokens.
"""
import importlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")
for k in ("NX_BASE_URL", "NX_MODEL", "NX_API_KEY", "NX_HOME", "NX_SESSIONS_DIR"):
    os.environ.pop(k, None)

import pytest


class _FakeMsg:
    def __init__(self, content):
        self.content = content


class _FakeChoice:
    def __init__(self, content):
        self.message = _FakeMsg(content)
        self.finish_reason = "stop"


class _FakeResp:
    def __init__(self, content):
        self.choices = [_FakeChoice(content)]
        self.usage = None

    def model_dump(self):
        return {"choices": [{"message": {"content": self.choices[0].message.content}}]}


class _FakeCompletions:
    def __init__(self):
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if getattr(self, "responses_empty", False):
            return _FakeResp("")
        return _FakeResp("fake summary of the conversation")


@pytest.fixture()
def nx_env(tmp_path, monkeypatch):
    os.environ["NX_HOME"] = str(tmp_path / "nxhome")
    os.environ["NX_ENV_FILE"] = str(tmp_path / "env")
    os.environ["NX_SESSIONS_DIR"] = str(tmp_path / "nxhome" / "sessions")
    os.environ.pop("NX_COMPRESS_KEEP_TOKENS", None)
    os.environ.pop("NX_COMPRESS_SOURCE", None)
    os.environ.pop("NX_COMPRESS_MODEL", None)
    monkeypatch.chdir(tmp_path)
    import nx
    importlib.reload(nx)
    nx.YOLO = True
    nx._state._UNDO_STACK.clear()
    try:
        os.unlink(os.path.join(str(nx._state.SESSION_HOME), "undo.json"))
    except OSError:
        pass
    # Fake the active model client: compress()/undo tests must not touch network.
    class _C:
        base_url = "http://fake"

    nx._state.client = _C()
    nx._state.MODEL = "test-model"
    nx._state.ACTIVE = None
    yield nx, tmp_path
    nx.YOLO = False
    nx._state._UNDO_STACK.clear()
    nx._state._TOOL_RESULT_CACHE.clear()


# --- 2.2: one call, one checkpoint ---------------------------------------------

def test_delete_file_via_run_tool_pushes_one_checkpoint(nx_env):
    nx, tmp = nx_env
    p = tmp / "victim.txt"
    p.write_text("precious")
    out = nx.run_tool("delete_file", {"path": str(p)})
    assert out.startswith("deleted")
    from nx._undo import undo_last, list_checkpoints
    assert len(list_checkpoints()) == 1, list_checkpoints()
    _, msg = undo_last()
    assert "delete_file" in msg and p.exists()
    # the duplicate is gone: the next press has nothing to undo
    _, msg2 = undo_last()
    assert msg2 == "nothing to undo"


def test_repeated_writes_to_one_file_collapse_into_one_press(nx_env):
    nx, tmp = nx_env
    p = tmp / "w.txt"
    p.write_text("v1")
    nx.run_tool("write_file", {"path": str(p), "content": "v2"})
    nx.run_tool("write_file", {"path": str(p), "content": "v3"})
    from nx._undo import undo_last
    entry, msg = undo_last()
    # One press = one write undone: the checkpoint holds the file's content at
    # the START of the most recent write (v2), i.e. the state the user last saw
    # before the latest change. The older duplicate never stacked.
    assert p.read_text() == "v2", p.read_text()
    _, msg2 = undo_last()
    assert msg2 == "nothing to undo", msg2


def test_delete_file_guard_fires_when_changed_during_approval(nx_env, monkeypatch):
    nx, tmp = nx_env
    p = tmp / "g.txt"
    p.write_text("original")
    real_confirm = nx._confirm
    seen = {}

    def fake_confirm(action, preview=None):
        seen["called"] = True
        p.write_text("mutated during approval")
        return True

    monkeypatch.setattr(nx, "_confirm", fake_confirm)
    out = nx.delete_file(str(p))
    assert out.startswith("ERROR"), out
    assert "changed on disk" in out
    assert p.read_text() == "mutated during approval"  # nothing deleted


def test_sed_edit_stale_abort_pushes_no_checkpoint(nx_env, monkeypatch):
    nx, tmp = nx_env
    p = tmp / "s.txt"
    p.write_text("alpha\nbeta\n")
    real_stat = os.stat

    def fake_confirm(action, preview=None):
        # bump mtime past the pre-approval reading
        st = real_stat(p)
        os.utime(p, (st.st_atime, st.st_mtime + 10))
        return True

    monkeypatch.setattr(nx, "_confirm", fake_confirm)
    out = nx.sed_edit("beta", "BETA", str(p))
    assert out.startswith("ERROR") and "changed on disk" in out
    assert p.read_text() == "alpha\nbeta\n"  # not modified
    from nx._undo import list_checkpoints
    assert list_checkpoints() == [], list_checkpoints()


def test_sed_edit_success_still_undoable(nx_env, monkeypatch):
    nx, tmp = nx_env
    p = tmp / "s2.txt"
    p.write_text("alpha\nbeta\n")
    out = nx.sed_edit("beta", "BETA", str(p))
    assert out.startswith("edited")
    from nx._undo import undo_last
    _, msg = undo_last()
    assert "sed_edit" in msg and p.read_text() == "alpha\nbeta\n"


# --- 2.2: durability ------------------------------------------------------------

def test_undo_stack_persists_and_reloads(nx_env):
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "persist.txt"
    p.write_text("keep me")
    _undo.push_checkpoint("write_file", [_undo.snapshot(str(p))])
    # PF-05 (0.61.0): pushes are amortized, so the turn-boundary flush is what
    # writes undo.json — flush explicitly here, as the REPL does per turn.
    _undo.flush_undo_stack()
    path = _undo._undo_path()
    assert os.path.exists(path)
    assert (os.stat(path).st_mode & 0o777) == 0o600, oct(os.stat(path).st_mode)
    data = json.loads(open(path).read())
    assert data["version"] == 1 and data["entries"][0]["tool"] == "write_file"
    # a fresh process state reloads it
    nx._state._UNDO_STACK.clear()
    _undo._load_persisted()
    assert len(nx._state._UNDO_STACK) == 1
    entry, msg = _undo.undo_last()
    assert "write_file" in msg and p.read_text() == "keep me"
    # the pop persisted too
    nx._state._UNDO_STACK.clear()
    _undo._load_persisted()
    assert nx._state._UNDO_STACK == []


def test_clear_persisted_wipes_disk_state(nx_env):
    nx, tmp = nx_env
    from nx import _undo
    _undo.push_checkpoint("write_file", [{"path": "/tmp/x", "existed": False,
                                          "content": None}])
    _undo.flush_undo_stack()
    assert os.path.exists(_undo._undo_path())
    _undo.clear_persisted()
    assert not os.path.exists(_undo._undo_path())
    assert nx._state._UNDO_STACK == []


def test_corrupt_undo_file_starts_empty(nx_env):
    nx, tmp = nx_env
    from nx import _undo
    os.makedirs(nx._state.SESSION_HOME, exist_ok=True)
    with open(_undo._undo_path(), "w") as f:
        f.write("{not json")
    nx._state._UNDO_STACK.clear()
    _undo._load_persisted()  # must not raise
    assert nx._state._UNDO_STACK == []


def test_failed_restore_keeps_entry_pending(nx_env, monkeypatch):
    nx, tmp = nx_env
    from nx import _undo
    # A restore "failure" without real filesystem games: make the private
    # atomic write raise by pointing it at a directory path.
    doomed_dir = tmp / "not-a-file"
    doomed_dir.mkdir()
    _undo.push_checkpoint("write_file", [{"path": str(doomed_dir / "f.txt"),
                                          "existed": True, "content": "x"}])
    # Replace the parent dir with a FILE so open() inside it fails.
    import shutil
    shutil.rmtree(doomed_dir)
    doomed_dir.write_text("i am a file now")
    entry, msg = _undo.undo_last()
    assert msg.startswith("ERROR"), msg
    # the entry stays pending so the next press can retry
    assert len(nx._state._UNDO_STACK) == 1
    _, msg2 = _undo.undo_last()
    assert msg2.startswith("ERROR")


# --- 0.168.5 (audit P2-undo): mode-preserving restore + persist warning -------

def test_undo_restores_mode_and_exec_bit(nx_env):
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "deploy.sh"
    p.write_text("#!/bin/sh\necho hi\n")
    os.chmod(p, 0o755)
    nx.run_tool("write_file", {"path": str(p), "content": "#!/bin/sh\necho no\n"})
    assert os.stat(p).st_mode & 0o777 == 0o755  # edit preserved the mode
    entry, msg = _undo.undo_last()
    assert "reverted" in msg, msg
    assert p.read_text() == "#!/bin/sh\necho hi\n"
    # the undo must not have stripped the exec bit / group bits
    assert os.stat(p).st_mode & 0o777 == 0o755, oct(os.stat(p).st_mode)


def test_undo_preserves_mode_of_newly_created_file(nx_env):
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "made.sh"
    nx.run_tool("write_file", {"path": str(p), "content": "x"})
    os.chmod(p, 0o755)
    nx.run_tool("write_file", {"path": str(p), "content": "y"})
    _undo.undo_last()
    # the file being restored existed post-first-edit at 0755
    assert os.stat(p).st_mode & 0o777 == 0o755, oct(os.stat(p).st_mode)


def test_persist_failure_warns_once_then_stays_quiet(nx_env, monkeypatch, capsys):
    nx, tmp = nx_env
    from nx import _undo
    monkeypatch.setattr(_undo, "atomic_write_private",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("read-only home")))
    _undo._PERSIST_WARNED = False
    _undo.push_checkpoint("write_file", [{"path": "/tmp/x", "existed": False,
                                          "content": None}])
    _undo.flush_undo_stack()
    out1 = capsys.readouterr().out
    assert "could not persist the undo stack" in out1, out1
    assert "not survive a restart" in out1
    # the next failing persist is silent (one warning per streak)
    _undo.push_checkpoint("write_file", [{"path": "/tmp/y", "existed": False,
                                          "content": None}])
    _undo.flush_undo_stack()
    assert capsys.readouterr().out == ""
    # recovery resets the latch: a later failure warns again
    monkeypatch.setattr(_undo, "atomic_write_private",
                        lambda *a, **k: None)
    _undo.persist_undo_stack()
    monkeypatch.setattr(_undo, "atomic_write_private",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("gone again")))
    _undo._mark_dirty()
    _undo.flush_undo_stack()
    assert "could not persist the undo stack" in capsys.readouterr().out
    # and the call itself never raises
    _undo.persist_undo_stack()


# --- data-loss guard (stale/cross-session checkpoints) -------------------------

def test_undo_refuses_when_file_changed_since_checkpoint(nx_env):
    """The undo stack is persistent and cross-session: a checkpoint loaded
    later can be older than edits made since. undo_last() must NOT blindly
    rewrite the snapshot's old content over newer bytes (which leaves the git
    index holding the newer content — the "staged diff = inverse of unstaged
    diff" mirror state)."""
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "guarded.txt"
    p.write_text("v1")
    # A real tool call: the dispatcher pushes AFTER write_file lands on disk, so
    # the entry records the file's post-tool content hash (after_sha).
    nx.run_tool("write_file", {"path": str(p), "content": "v2"})
    assert p.read_text() == "v2"
    # Simulate another session / an editor changing the file after the push.
    p.write_text("v3 from another session")
    entry, msg = _undo.undo_last()
    assert msg.startswith("ERROR"), msg
    assert "changed since checkpoint" in msg and str(p) in msg
    assert p.read_text() == "v3 from another session"  # NOT reverted
    # A fully-skipped entry stays pending, exactly like a failed restore.
    assert len(nx._state._UNDO_STACK) == 1


def test_undo_still_reverts_when_file_unchanged(nx_env):
    """The guard is not over-eager: an untouched file still reverts."""
    nx, tmp = nx_env
    p = tmp / "ok.txt"
    p.write_text("v1")
    nx.run_tool("write_file", {"path": str(p), "content": "v2"})
    from nx._undo import undo_last
    _, msg = undo_last()
    assert "reverted" in msg and p.read_text() == "v1"


def test_after_sha_survives_persist_and_reload(nx_env):
    """The guard field must round-trip through undo.json so a fresh session
    (which loads the persisted stack) enforces it too."""
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "r.txt"
    p.write_text("before")
    nx.run_tool("write_file", {"path": str(p), "content": "after"})
    _undo.flush_undo_stack()
    nx._state._UNDO_STACK.clear()
    _undo._load_persisted()  # fresh-process reload
    assert "after_sha" in nx._state._UNDO_STACK[-1]["files"][0]
    p.write_text("changed behind the session's back")
    _, msg = _undo.undo_last()
    assert msg.startswith("ERROR") and "changed since checkpoint" in msg, msg
    assert p.read_text() == "changed behind the session's back"


def test_legacy_entry_without_after_sha_still_restores(nx_env):
    """Backwards compat: an old-format persisted entry carries no after_sha and
    keeps the pre-0.104 blind-restore behavior."""
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "legacy.txt"
    p.write_text("newer content")
    # Hand-built entry, as loaded from a pre-0.104 undo.json: no after_sha.
    nx._state._UNDO_STACK.append({"tool": "write_file", "ts": 0.0,
                                  "files": [{"path": str(p), "existed": True,
                                             "content": "orig"}]})
    _, msg = _undo.undo_last()
    assert "reverted" in msg and p.read_text() == "orig"


def test_pending_delete_sentinel_blocks_recreate(nx_env):
    """A pending delete stamps the "" sentinel; if the file was recreated after
    the delete (cross-session), undo must skip rather than os.remove it."""
    nx, tmp = nx_env
    from nx import _undo
    p = tmp / "gone.txt"
    p.write_text("x")
    nx.run_tool("delete_file", {"path": str(p)})
    assert not p.exists()
    p.write_text("recreated by another session")  # sentinel "" no longer matches
    _, msg = _undo.undo_last()
    assert msg.startswith("ERROR") and "changed since checkpoint" in msg, msg
    assert p.exists() and p.read_text() == "recreated by another session"


# --- 2.4: compression v2 --------------------------------------------------------

def _mk(nx):
    class _Chat:
        pass

    client = type("C", (), {})()
    client.base_url = "http://fake"
    client.chat = _Chat()
    client.chat.completions = _FakeCompletions()
    nx._state.client = client
    return client


def test_digest_is_reused_append_only(nx_env):
    nx, tmp = nx_env
    client = _mk(nx)
    from nx import _compress as cp
    msgs = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j // 2}"}
        for j in range(20)]
    r1 = cp.compress(msgs, auto=False)
    assert r1 is not None
    digest1 = msgs[1]["content"]
    n_summary_msgs = sum(1 for m in msgs if cp._is_summary_msg(m))
    assert n_summary_msgs == 1
    # second fold: everything between the digest and the new tail
    msgs += [{"role": "user" if j % 2 == 0 else "assistant", "content": f"more {j // 2}"}
             for j in range(20)]
    old_prefix = digest1[:200]
    r2 = cp.compress(msgs, auto=False)
    assert r2 is not None
    assert sum(1 for m in msgs if cp._is_summary_msg(m)) == 1, "still one digest"
    assert msgs[1]["content"].startswith(old_prefix), "prefix bytes must never change"
    assert len(msgs[1]["content"]) > len(digest1), "digest grew append-only"
    # the fresh digest was NOT built from the old digest's text
    prompt = client.chat.completions.requests[-1]["messages"][0]["content"]
    assert "turn 0" in prompt or "more 0" in prompt  # new material summarized
    assert "fake summary of the conversation" not in prompt, "old digest not re-summarized"


def test_digest_writes_the_standardized_structure(nx_env):
    """0.175.0: one standard digest shape for every fold path.

    Harness framing first (counts header, opening note, `Summary:` label), then
    the model's numbered sections from the shared COMPRESS_DIGEST_PROMPT. The
    first line is load-bearing — both _SUMMARY_HEADER_RE copies anchor with ^,
    and a miss makes a post-fold save look like a fork."""
    import re

    nx, tmp = nx_env
    client = _mk(nx)
    from nx import _compress as cp
    from nx import _prompts as P
    from nx import _sessions_fs
    msgs = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j // 2}"}
        for j in range(20)]
    assert cp.compress(msgs, auto=False) is not None

    digest = msgs[1]["content"]
    lines = digest.split("\n")
    assert lines[0].startswith("[Compressed context — ")
    assert cp._SUMMARY_HEADER_RE.match(digest)
    assert _sessions_fs._SUMMARY_HEADER_RE.match(digest), "both regex copies match"
    assert lines[1] == P.DIGEST_OPENING_NOTE
    assert lines[2] == ""
    assert lines[3] == P.DIGEST_SUMMARY_LABEL

    # the fold prompt asks for exactly the 10 canonical sections, in order,
    # and no longer asks the model to list the user's turns (0.176.0)
    prompt = client.chat.completions.requests[-1]["messages"][0]["content"]
    assert re.findall(r"(?m)^(\d+)\. ", prompt) == [str(n) for n in range(1, 11)]
    for head in ("PRIMARY REQUEST AND INTENT", "KEY TECHNICAL CONCEPTS",
                 "FILES AND CODE SECTIONS", "ERRORS AND FIXES", "PROBLEM SOLVING",
                 "DECISIONS AND WHY", "LEARNED RULES AND PRECEDENCE",
                 "PENDING TASKS", "CURRENT WORK", "NEXT STEP"):
        assert head in prompt, head
    assert "ALL USER MESSAGES" not in prompt, "harness owns the turn log now"
    assert "memory_write" in prompt, "the digest still nudges cross-session notes"

    # the harness writes the human-turn log itself, verbatim, from the region
    assert P.DIGEST_USER_LOG_HEADER in digest
    log = digest.split(P.DIGEST_USER_LOG_HEADER)[1]
    assert "1. turn 0" in log and "9. turn 8" in log, log
    assert "turn 9" not in log, "the kept tail is not logged (it stays verbatim)"

    # a repeat fold appends: its own counts line + label, never a 2nd opening note
    msgs += [{"role": "user" if j % 2 == 0 else "assistant", "content": f"more {j // 2}"}
             for j in range(20)]
    assert cp.compress(msgs, auto=False) is not None
    grown = msgs[1]["content"]
    assert grown.count(P.DIGEST_OPENING_NOTE) == 1, "opening note stated once per digest"
    assert grown.count(P.DIGEST_SUMMARY_LABEL) == 2, "one label per fold"
    assert cp._SUMMARY_HEADER_RE.match(grown)
    # and the second log continues numbering instead of restarting at 1. The
    # previous fold's kept tail is re-folded here, so `turn 9` (kept verbatim
    # last time, never logged) is block 2's first entry: no turn is logged twice.
    blocks = grown.split(P.DIGEST_USER_LOG_HEADER)[1:]
    assert len(blocks) == 2, blocks
    assert blocks[0].count(". turn ") == 9, blocks[0]
    assert "1. turn 9" not in blocks[0] and "10. turn 9" in blocks[1], blocks[1]
    assert "more 0" in blocks[1] and "more 0" not in blocks[0], blocks[0]


def test_user_turn_log_separates_the_human_from_the_harness(nx_env):
    """0.176.0: injected notes are user-role, so the fold transcript cannot tell
    the model which `[user]` line was the human. `_render` labels them
    `[harness]` and `_user_turn_log` lists only the human ones -- including the
    text a steering note wraps, which IS human."""
    nx, tmp = nx_env
    from nx import _compress as cp
    from nx._surfaces import STEER_WRAP
    msgs = [
        {"role": "user", "content": "make the parser faster"},
        {"role": "user", "content": "[Runtime note: a command you ran just backgrounded]"},
        {"role": "user", "content": f"{STEER_WRAP}\nno, use a cache instead"},
        {"role": "user", "content": "[Auto-continuation: a background job finished]"},
        {"role": "user", "content": "[Plan mode active — goal: ship it]"},
        {"role": "user", "content": "[bug] the parser drops the second arg"},
        {"role": "assistant", "content": "on it"},
    ]
    log = cp._user_turn_log(msgs)
    assert log.split("\n")[1:] == [
        "1. make the parser faster",
        "2. no, use a cache instead",
        "3. [bug] the parser drops the second arg",
    ], log
    # a bracketed-but-genuine turn survives; the injected ones (incl. an
    # auto-continuation wake, which is the harness resuming its own plan)
    # are not the human speaking
    for leak in ("Runtime note", "Plan mode", "Auto-continuation"):
        assert leak not in log, leak
    # long turns are clipped, and an all-injected region logs nothing
    long = cp._user_turn_log([{"role": "user", "content": "x" * 900}])
    assert long.endswith("…") and len(long) < 600, long
    assert cp._user_turn_log([{"role": "user",
                               "content": "[Runtime note: nothing human here]"}]) == ""
    # numbering resumes from a prior block's highest entry
    assert cp._logged_user_turns(log) == 3
    assert cp._logged_user_turns("no log here") == 0

    # _render must show the distinction to the summarizer instead of `[user]`
    client = _mk(nx)
    body = [{"role": "user", "content": "real ask"},
            {"role": "assistant", "content": "working"},
            {"role": "user", "content": "[Runtime note: bg job done]"}] * 6
    cp.compress([{"role": "system", "content": nx.SYSTEM}] + body, auto=False)
    prompt = client.chat.completions.requests[-1]["messages"][0]["content"]
    assert "[user] real ask" in prompt, prompt[:400]
    assert "[harness] [Runtime note: bg job done]" in prompt, prompt[:400]

    # text-protocol tool results ride in user-role messages too: machine, and
    # labelled `[tool]` (native mode shows the same bytes as `[tool]`)
    tp = [{"role": "user", "content": "check the tests"},
          {"role": "assistant", "content": "running"},
          {"role": "user", "content": "Observation (run_bash): 3 passed\n\n"
                                      "Observation (read_file): def f(): ..."}] * 6
    cp.compress([{"role": "system", "content": nx.SYSTEM}] + tp, auto=False)
    prompt = client.chat.completions.requests[-1]["messages"][0]["content"]
    assert "[tool] Observation (run_bash)" in prompt, prompt[-600:]
    assert "[user] Observation" not in prompt
    # and a text-protocol session's turn log holds only its real human asks
    log2 = cp._user_turn_log(tp[:3])
    assert "Observation" not in log2 and "1. check the tests" in log2, log2


def test_token_target_grows_the_kept_tail(nx_env, monkeypatch):
    nx, tmp = nx_env
    _mk(nx)
    from nx import _compress as cp
    monkeypatch.setattr(nx._state, "COMPRESS_KEEP_TOKENS", 400)
    # ~4 turns of 400-char bodies under the shared chars/3.5 estimator
    # (~112 tok/msg — well over the 400-token target per kept turn).
    msgs = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user" if j % 2 == 0 else "assistant",
         "content": f"turn {j // 2} " + "w" * 380}
        for j in range(30)]
    r = cp.compress(msgs, auto=False)
    assert r is not None and r[0] >= 2, r
    # a body entirely inside the target → nothing to fold
    small = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user", "content": f"t{j}"} for j in range(6)]
    assert cp.compress(small, auto=False) is None


def test_window_derived_token_target_auto_only(nx_env, monkeypatch):
    nx, tmp = nx_env
    _mk(nx)
    from nx import _compress as cp

    class _Src:
        name = "fake"

        def resolve_context_window(self, model=None, force=False):
            return 12000

        def extra_request_kwargs(self):
            return {}

    # auto with a known window: target = 3000 tok = 12000 chars → the tiny
    # turns all fit → nothing to fold
    tiny = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user", "content": f"t{j}"} for j in range(10)]
    nx._state.ACTIVE = _Src()
    assert cp.compress(tiny, auto=True) is None
    # manual: count semantics unchanged (COMPRESS_KEEP=2)
    r = cp.compress(tiny, auto=False)
    assert r is not None and r[0] == nx.COMPRESS_KEEP, r
    nx._state.ACTIVE = None


def test_fold_spills_big_tool_results_before_summarizing(nx_env):
    nx, tmp = nx_env
    client = _mk(nx)
    from nx import _compress as cp
    big = "z" * 20000 + "\nEND-MARKER-should-not-appear"
    msgs = [{"role": "system", "content": nx.SYSTEM},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {
                    "name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": big},
            {"role": "user", "content": "go on"}]
    r = cp.compress(msgs, keep=1, auto=False)
    assert r is not None
    prompt = client.chat.completions.requests[-1]["messages"][0]["content"]
    # The full blob never reaches the fold prompt: the stub (echo + saved-to
    # note) replaced it, and _render's per-message 2000-char cap bounds the
    # echo. The END-MARKER lived at the far end of the blob — it must be gone.
    assert "END-MARKER" not in prompt
    assert prompt.count("z") < 6000, prompt.count("z")
    # the spill file exists and holds the full text
    odir = os.path.join(str(nx._state.SESSION_HOME), "overflow")
    assert os.path.isdir(odir) and os.listdir(odir)


def test_compress_ledger_records_counts_and_ranges(nx_env):
    """Phase 2: a completed fold records a counts+indexes-only ledger keyed by
    PRE-compression indexes; a failed/no-op fold records nothing."""
    nx, tmp = nx_env
    client = _mk(nx)
    from nx import _compress as cp
    msgs = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j // 2}"}
        for j in range(10)]
    before = len(msgs)
    r = cp.compress(msgs, auto=False)
    assert r is not None
    led = nx._state._LAST_COMPRESSION
    assert led is not None
    assert led["before_messages"] == before
    assert led["after_messages"] == len(msgs)
    assert led["kept"] == 1 + nx.COMPRESS_KEEP  # system + verbatim tail
    assert led["summarized"] == (before - led["kept"] - led["pinned"]
                                  - led["dropped"])
    assert led["dropped"] == 0
    assert led["pinned"] == 0
    assert led["summary_tokens_est"] > 0
    assert led["ts"] > 0
    covered = []
    for rng in led["ranges"]:
        assert rng["action"] in ("dropped", "summarized", "pinned-kept", "kept")
        assert 0 <= rng["start"] < rng["end"] <= before
        assert not any(k in rng for k in ("content", "text", "role"))
        covered.extend(range(rng["start"], rng["end"]))
    # every pre-compression message is accounted for exactly once
    assert sorted(covered) == list(range(before))

    # failure path: empty summary → ledger unchanged
    client.chat.completions.responses_empty = True
    stale = dict(led)
    bad = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user", "content": f"u{j}"} for j in range(10)]
    assert cp.compress(bad, auto=False) is None
    assert nx._state._LAST_COMPRESSION == stale


def test_compress_ledger_marks_pinned_turns_kept(nx_env):
    """Phase 2: pinned messages inside the folded region survive verbatim and
    the ledger shows them as their own pinned-kept range."""
    nx, tmp = nx_env
    _mk(nx)
    from nx import _compress as cp
    msgs = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j // 2}"}
        for j in range(10)]
    before = len(msgs)
    # pin body index 1 (pre-compression message index 2)
    nx._state._CTX_PINNED = [2]
    try:
        r = cp.compress(msgs, auto=False)
        assert r is not None
    finally:
        nx._state._CTX_PINNED = []
    led = nx._state._LAST_COMPRESSION
    assert led is not None and led["pinned"] == 1
    assert led["summarized"] == (led["before_messages"] - led["kept"]
                                  - led["pinned"] - led["dropped"])
    pk = [rng for rng in led["ranges"] if rng["action"] == "pinned-kept"]
    assert len(pk) == 1 and pk[0]["start"] == 2 and pk[0]["end"] == 3
    assert all(rng["action"] != "dropped" for rng in led["ranges"])


def test_compress_call_is_bounded_and_routable(nx_env):
    nx, tmp = nx_env
    from nx import _compress as cp
    from nx._sources import Source
    client = _mk(nx)

    def _msgs():
        return [{"role": "system", "content": nx.SYSTEM}] + [
            {"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j // 2}"}
            for j in range(10)]

    # default: active client, bounded summary
    r = cp.compress(_msgs(), auto=False)
    assert r is not None
    kw = client.chat.completions.requests[-1]
    assert kw["max_tokens"] == nx.COMPRESS_SUMMARY_TOKENS, kw
    assert kw["model"] == "test-model"
    # routing: a configured compress source wins for the fold call
    cheap = type("Cheap", (), {})()
    cheap.chat = type("H", (), {})()
    cheap.chat.completions = _FakeCompletions()
    src = Source("cheap", "http://localhost:9/v1", "k", model="default-cheap")
    src.client = cheap
    nx._state.SOURCES["cheap"] = src
    nx._state.COMPRESS_SOURCE = "cheap"
    nx._state.COMPRESS_MODEL = "small-model"
    r2 = cp.compress(_msgs(), auto=False)
    assert r2 is not None
    kw2 = cheap.chat.completions.requests[-1]
    assert kw2["model"] == "small-model" and kw2["max_tokens"] == nx.COMPRESS_SUMMARY_TOKENS
    # the active client was not used for the routed fold
    assert len(client.chat.completions.requests) == 1
    # unknown source → fall back to the active client, warn once
    nx._state.SOURCES.pop("cheap")
    nx._state.COMPRESS_SOURCE = "nope"
    nx._state._COMPRESS_SOURCE_WARNED = False
    r3 = cp.compress(_msgs(), auto=False)
    assert r3 is not None
    assert len(client.chat.completions.requests) == 2


def test_compress_for_overrun_still_honors_explicit_keep(nx_env):
    nx, tmp = nx_env
    calls = []

    def fake_compress(msgs, keep=None, auto=False):
        calls.append((keep, auto))
        return (keep or 2, 5, 10)

    nx.compress = fake_compress
    msgs = [{"role": "system", "content": "S"}] + [
        {"role": "user", "content": f"u{i}"} for i in range(20)]
    from nx import _compress as cp
    assert cp._compress_for_overrun(msgs, tier=1) is True
    assert calls[-1][0] is not None and calls[-1][1] is True


# --- 0.180.0: the delegated-work ledger rides every fold ----------------------

_DELEG_SPAWN = ("[background sub-agent] job agent-1-ab12cd\n"
                "instruction: map the compression call graph\n"
                "The agent is running in the background.")
_DELEG_NOTE = ("[Runtime note: background sub-agent agent-1-ab12cd after 9/250 "
               "turns finished [exit: DONE] via explicit. Its answer:\nGraph "
               "mapped.\nFull report: /tmp/agents/agent-1-ab12cd.md — "
               "read_file it for the rest.]")
_DELEG_SPAWN2 = ("[background sub-agent] job agent-2-ee9900\n"
                 "instruction: audit the ledger scanner\n"
                 "The agent is running in the background.")


def _plain_pair(off):
    return [{"role": "user", "content": f"turn {off}"},
            {"role": "assistant", "content": f"reply {off}"}]


def _deleg_msgs():
    msgs = [{"role": "tool", "tool_call_id": "c0", "content": _DELEG_SPAWN},
            {"role": "assistant", "content": "reply 0"},
            {"role": "user", "content": _DELEG_NOTE}]
    for i in range(1, 9):
        msgs += _plain_pair(i)
    return msgs


def test_fold_writes_the_delegation_ledger_and_repeat_fold_dedupes(nx_env):
    """End-to-end through compress(): the ledger block lands inside the digest
    after the user-turn log, and a repeat fold lists only the NEW job."""
    nx, tmp = nx_env
    _mk(nx)
    from nx import _compress as cp
    from nx import _prompts as P
    msgs = [{"role": "system", "content": nx.SYSTEM}] + _deleg_msgs()
    assert cp.compress(msgs, auto=False, keep=2) is not None
    digest = msgs[1]["content"]

    assert P.DIGEST_DELEGATION_LOG_HEADER in digest, digest
    # lines 1/2/3 (counts header, opening note, Summary label) are untouched
    lines = digest.split("\n")
    assert lines[0].startswith("[Compressed context — ")
    assert lines[1] == P.DIGEST_OPENING_NOTE
    assert lines[3] == P.DIGEST_SUMMARY_LABEL
    assert cp._SUMMARY_HEADER_RE.match(digest)
    # the ledger rides AFTER the user-turn log; both are harness-written
    assert digest.index(P.DIGEST_USER_LOG_HEADER) < \
        digest.index(P.DIGEST_DELEGATION_LOG_HEADER)
    block = digest.split(P.DIGEST_DELEGATION_LOG_HEADER)[1]
    assert "agent-1-ab12cd" in block, block
    assert "delivered" in block, block
    assert "/tmp/agents/agent-1-ab12cd.md" in block, block
    # the digest prompt now says the harness appends BOTH blocks
    from nx import _prompts
    assert "DELEGATED" in _prompts.COMPRESS_DIGEST_PROMPT
    assert "do not reproduce either" in _prompts.COMPRESS_DIGEST_PROMPT

    # repeat fold: job 1's turns are re-folded alongside a NEW job, and the
    # second block carries only agent-2 — agent-1 is already on the record.
    msgs += [{"role": "tool", "tool_call_id": "c20", "content": _DELEG_SPAWN2},
             {"role": "assistant", "content": "reply 20"}]
    msgs += _plain_pair(21) + _plain_pair(22)
    assert cp.compress(msgs, auto=False, keep=2) is not None
    grown = msgs[1]["content"]
    blocks = grown.split(P.DIGEST_DELEGATION_LOG_HEADER)[1:]
    assert len(blocks) == 2, blocks
    assert "agent-2-ee9900" in blocks[1], blocks[1]
    assert "agent-1-ab12cd" not in blocks[1], \
        "a repeat fold never restates an already-listed job"


def test_async_fold_ledger_is_snapshot_deterministic(nx_env):
    """The async fold's apply check compares a fingerprint of the LIVE region
    against the snapshot's, so the fold's OUTPUT must depend on nothing but the
    region's bytes: identical transcripts have to produce byte-identical
    digests, including the ledger. That only holds if the ledger is derived from
    the messages it was given (never from live job state), which is exactly the
    contract `_delegation_ledger` documents."""
    nx, tmp = nx_env
    _mk(nx)
    from nx import _compress as cp
    from nx import _prompts as P

    direct = [{"role": "system", "content": nx.SYSTEM}] + _deleg_msgs()
    assert cp.compress(direct, auto=False, keep=2) is not None

    # The async path: snapshot → fold over the copy → copy back. Same input
    # bytes in, so identical digest bytes must come out.
    from nx._session_save import snapshot_messages
    snap = snapshot_messages([{"role": "system", "content": nx.SYSTEM}]
                             + _deleg_msgs())
    assert cp._region_fingerprint(snap) == cp._region_fingerprint(
        [{"role": "system", "content": nx.SYSTEM}] + _deleg_msgs())
    assert cp.compress(snap, auto=False, keep=2) is not None

    assert snap[1]["content"] == direct[1]["content"], \
        "an async fold must not write a ledger the sync fold would not"
    assert P.DIGEST_DELEGATION_LOG_HEADER in snap[1]["content"]

    # and the ledger really ignores live job state: seeding the registry with a
    # DIFFERENT job that "finished" changes nothing about the fold's bytes.
    import nx._subagent as sa
    direct2 = [{"role": "system", "content": nx.SYSTEM}] + _deleg_msgs()
    sa._ASYNC_AGENTS["agent-77777777"] = {"status": "finished", "answer": "x",
                                          "instruction": "unrelated live job",
                                          "report": "/tmp/agents/live.md"}
    try:
        assert cp.compress(direct2, auto=False, keep=2) is not None
    finally:
        sa._ASYNC_AGENTS.pop("agent-77777777", None)
    assert direct2[1]["content"] == direct[1]["content"], \
        "live job registry state leaked into the digest"
    assert "agent-77777777" not in direct2[1]["content"]


def test_repeat_fold_survives_a_parts_list_digest(nx_env):
    """A digest whose content is a PARTS LIST must not fail the next fold.

    _is_summary_msg accepts a digest on its `_digest` marker before it checks
    isinstance(content, str), so a list-content digest still becomes
    `prior_summary` — and the three harness-written blocks it feeds (user-turn
    log, delegated-work ledger, work ledger) are all str-only. 0.116.0's
    text_ref leak produced exactly this shape and /compress died with
    `'list' object has no attribute 'rfind'` inside _logged_user_turns. """
    nx, tmp = nx_env
    from nx import _compress as cp
    from nx import _prompts as P

    def _grown(msgs, base):
        return msgs + [{"role": "user" if j % 2 == 0 else "assistant",
                        "content": f"more {j // 2}"} for j in range(20)]

    # fold once, normally, so a real digest with a real user-turn log exists
    msgs = [{"role": "system", "content": nx.SYSTEM}] + [
        {"role": "user" if j % 2 == 0 else "assistant", "content": f"turn {j // 2}"}
        for j in range(20)]
    _mk(nx)
    assert cp.compress(msgs, auto=False) is not None
    digest1 = msgs[1]["content"]
    assert P.DIGEST_USER_LOG_HEADER in digest1

    # (a) parts-list digest: the fold must still continue the numbering
    grown = _grown(list(msgs), digest1)
    grown[1] = dict(msgs[1], content=[{"type": "text", "text": digest1}])
    assert grown[1].get("_digest"), "the marker is what keeps it a digest"
    assert cp.compress(grown, auto=False) is not None, "fold crashed on list content"
    blocks = grown[1]["content"].split(P.DIGEST_USER_LOG_HEADER)[1:]
    assert len(blocks) == 2, blocks
    assert "10. turn 9" in blocks[1], \
        f"numbering restarted instead of continuing: {blocks[1][:200]}"

    # (b) the leaked shape itself: a text_ref part must degrade, not raise
    from nx import _sessions_fs as fs
    ref = fs._text_to_ref(digest1)
    assert ref is not None
    leaked = _grown(list(msgs), digest1)
    leaked[1] = dict(msgs[1], content=[dict(ref, **{"str": True})])
    assert cp.compress(leaked, auto=False) is not None, "fold raised on a text_ref digest"
