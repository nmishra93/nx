#!/usr/bin/env python3
"""Regression tests for the clobber guard (0.104.2).

run_bash had no static write coverage (the write fence's own docstring
records the gap): a YOLO-mode session destroyed a populated ~/.env with
`cat > ~/.env` — a truncation no tool showed a diff for and nothing
backed up. The guard forces an approval prompt (even in YOLO) when a
command would TRUNCATE an existing, non-empty file. Appends, FD
duplication, new files and empty targets stay prompt-free.
"""
import os
import sys
import tempfile

_tmp = tempfile.mkdtemp(prefix="nx-clobber-")
os.environ["NX_SESSIONS_DIR"] = _tmp
os.environ["NX_HOME"] = _tmp
for k in list(os.environ):
    if k.startswith("NX_") and k not in ("NX_HOME", "NX_SESSIONS_DIR"):
        del os.environ[k]
os.environ["NX_ENV_FILE"] = "/dev/null"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from nx._clobber import clobber_targets, _redirect_targets  # noqa: E402


def _seed(name="f.txt", content="content\n"):
    p = os.path.join(_tmp, name)
    with open(p, "w") as f:
        f.write(content)
    return p


def test_simple_truncate_matches():
    p = _seed()
    assert clobber_targets("cat > " + p) == [p]


def test_heredoc_truncate_matches():
    p = _seed()
    cmd = "cat > " + p + " <<'EOF'\nnew body\nEOF"
    assert clobber_targets(cmd) == [p]


def test_append_is_not_a_truncation():
    p = _seed()
    assert clobber_targets("echo hi >> " + p) == []


def test_fd_duplication_is_not_a_file_truncation():
    p = _seed()
    assert clobber_targets("cmd 2>&1 | tee " + p) == [p]  # tee target is a real truncation (0.181.0)
    assert clobber_targets("cmd >" + p + " 2>&1") == [p]  # the > still truncates


def test_stderr_truncate_counts():
    p = _seed()
    assert clobber_targets("cmd 2> " + p) == [p]


def test_new_file_is_free():
    new = os.path.join(_tmp, "never-existed.txt")
    assert clobber_targets("cmd > " + new) == []


def test_empty_target_is_free():
    p = _seed("empty.txt", "")
    assert clobber_targets("cmd > " + p) == []


def test_quoted_target():
    p = _seed("has space.txt")
    assert clobber_targets("cmd > '" + p + "'") == [p]
    assert clobber_targets('cmd > "' + p + '"') == [p]


def test_unexpanded_variable_is_skipped_not_guessed():
    assert clobber_targets("cmd > $HOME/whatever") == []


def test_no_redirection_no_match():
    p = _seed()
    assert clobber_targets("grep x " + p) == []
    assert _redirect_targets("echo done") == []


def test_tee_truncate_matches():
    # 0.181.0: `grep '>' data.fasta | tee data.fasta` — the FASTA-header
    # hunting idiom — used to bypass the redirection-only guard entirely.
    p = _seed("data.fasta", ">s1\nACGT\n")
    assert clobber_targets("grep '>' " + p + " | tee " + p) == [p]


def test_tee_append_is_free():
    p = _seed("data.fasta", ">s1\nACGT\n")
    assert clobber_targets("cmd | tee -a " + p) == []
    assert clobber_targets("cmd | tee --append " + p) == []


def test_tee_flags_are_not_operands():
    p = _seed()
    assert clobber_targets("cmd | tee -p " + p) == [p]
    assert clobber_targets("cmd | tee -p -i " + p) == [p]


def test_truncate_zero_matches():
    p = _seed()
    assert clobber_targets("truncate -s 0 " + p) == [p]


def test_cp_devnull_matches():
    p = _seed()
    assert clobber_targets("cp /dev/null " + p) == [p]


def test_dd_of_matches():
    p = _seed()
    assert clobber_targets("dd if=/dev/zero of=" + p + " bs=1 count=0") == [p]


def test_sort_inplace_matches_but_distinct_output_is_free():
    p = _seed()
    assert clobber_targets("sort " + p + " -o " + p) == [p]
    out2 = os.path.join(_tmp, "sorted.txt")
    assert clobber_targets("sort " + p + " -o " + out2) == []


def test_no_space_redirect_matches():
    p = _seed()
    assert clobber_targets("python x.py>" + p) == [p]
    assert clobber_targets("python x.py 2>" + p) == [p]


def test_relative_target_resolves_against_cwd():
    # 0.181.0: the guard used to stat the process cwd, so a sub-agent in a
    # worktree (or `cd dir && …`) skipped the prompt while the real file
    # died. Relative targets must resolve against the shell's cwd argument.
    d = os.path.join(_tmp, "sub")
    os.makedirs(d, exist_ok=True)
    rel = "data.fasta"
    p = os.path.join(d, rel)
    with open(p, "w") as f:
        f.write(">s1\nACGT\n")
    assert clobber_targets("grep '>' " + rel + " > " + rel, cwd=d) == [p]
    assert clobber_targets("grep '>' " + rel + " > " + rel) == []  # wrong-dir stat skips, as before


def test_guard_message_shows_command():
    from nx._clobber import clobber_guard_message
    msg = clobber_guard_message(["a.fasta"], "grep '>' x | tee a.fasta && echo done")
    assert "grep '>' x" in msg and "TRUNCATES" in msg


def test_kill_switch():
    p = _seed()
    os.environ["NX_CLOBBER_GUARD"] = "0"
    try:
        assert clobber_targets("cat > " + p) == []
    finally:
        del os.environ["NX_CLOBBER_GUARD"]


def test_log_and_temp_extensions_are_exempt():
    p = _seed("run.log")
    assert clobber_targets("cmd > " + p) == []
    assert _redirect_targets("cmd > " + p) == [p]  # still a target, just exempt


def test_log_extension_opt_out():
    p = _seed("run.log")
    os.environ["NX_CLOBBER_LOG_EXTENSIONS"] = "0"
    try:
        assert clobber_targets("cmd > " + p) == [p]
    finally:
        del os.environ["NX_CLOBBER_LOG_EXTENSIONS"]


def test_lock_and_dotfiles_are_never_exempt():
    p = _seed("bench.lock")
    d = _seed(".myapp.env")
    assert clobber_targets("cmd > " + p) == [p]
    assert clobber_targets("cmd > " + d) == [p and d]
    k = _seed("server.pem")
    assert clobber_targets("cmd > " + k) == [k]


def test_nx_state_dir_scratch_is_exempt():
    # 0.145.x: files under the repo's .nx/ state dir are nx's own scratch
    # (tmp patches, plans) — the model rewrites them every session, so
    # prompting trains Y-mashing. Traversal into a real target still prompts.
    d = os.path.join(_tmp, ".nx", "tmp")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "a7.patch")
    with open(p, "w") as f:
        f.write("patch\n")
    assert clobber_targets("git diff HEAD -- x > " + p) == []
    assert _redirect_targets("git diff HEAD -- x > " + p) == [p]
    real = _seed(".nx/real.env")
    assert clobber_targets("cat > " + real) == [real]


def test_dedup():
    p = _seed()
    assert clobber_targets("cat > " + p + " && cat > " + p) == [p]


def test_session_approval_is_not_re_asked():
    # 0.125.1, refined 0.183.0: one Y clears this session's re-asks for the
    # SAME file — but only while its contents are unchanged. A rewrite by
    # any other surface invalidates the claim and the guard re-prompts
    # (the approval covered what the user SAW, not the path forever).
    from nx._clobberclaim import approved_clobbers, mark_clobbered
    p = _seed()
    assert clobber_targets("cat > " + p) == [p]
    mark_clobbered([p])
    assert approved_clobbers([p]) == {p}
    assert clobber_targets("cat > " + p) == []
    assert clobber_targets("cmd > " + p + " 2>&1") == []
    # same size, different mtime → possibly different contents → re-prompt
    os.utime(p, None)
    assert clobber_targets("cat > " + p) == [p]
    mark_clobbered([p])
    # different size → re-prompt
    _seed("f.txt", "longer content\n")
    assert clobber_targets("cat > " + p) == [p]
    mark_clobbered([p])
    assert clobber_targets("cat > " + p) == []


def test_session_approval_is_path_normalized():
    from nx._clobberclaim import mark_clobbered
    p = _seed()
    mark_clobbered([p])
    assert clobber_targets("cat > " + os.path.join(_tmp, ".", "f.txt")) == []


def test_session_approval_does_not_cover_other_files():
    from nx._clobberclaim import mark_clobbered
    mark_clobbered([os.path.join(_tmp, "approved.txt")])
    p = _seed("other.txt")
    assert clobber_targets("cat > " + p) == [p]


def test_session_approval_is_process_scoped_not_persisted():
    # In-process only, like _stagedclaim: a fresh interpreter (a fresh nx
    # session) must still prompt the first time — the claim does not survive
    # the process that earned it.
    import subprocess
    p = _seed("fresh.txt")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.path.insert(0, %r); "
                    "from nx._clobberclaim import mark_clobbered; "
                    "mark_clobbered([%r])" % (here, p)], check=True)
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, %r); "
         "from nx._clobber import clobber_targets; "
         "print(clobber_targets('cat > ' + %r))" % (here, p)],
        capture_output=True, text=True)
    assert out.stdout.strip() == "[%r]" % p


def test_nontty_approval_defaults_to_deny():
    # 0.183.0: with no human behind stdin (pipe/closed), an empty line or EOF
    # is NOT consent — the old `input()` default-y answered queued newlines.
    import subprocess
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import sys; sys.path.insert(0, %r); "
            "from nx._approval import _ask_approval; "
            "print(_ask_approval('ok? [Y/n] '))" % here)
    for stdin_data in ("", "\n", "n\n"):
        out = subprocess.run(
            [sys.executable, "-c", code], input=stdin_data,
            capture_output=True, text=True, timeout=30)
        assert out.stdout.strip().split()[-1] == "n", (stdin_data, out.stdout)
    out = subprocess.run(
        [sys.executable, "-c", code], input="y\n",
        capture_output=True, text=True, timeout=30)
    assert out.stdout.strip().split()[-1] == "y"
