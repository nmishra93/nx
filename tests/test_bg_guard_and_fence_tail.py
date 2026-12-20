import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from nx import _fence
from nx import _state as st
from nx._bash_jobs import _shell_detach_trap


@pytest.mark.parametrize("cmd", [
    "nohup ./serve.sh > out 2>&1 & echo pid $!",
    "./tail_log.sh &",
    "cd p && setsid ./x",
    "./a.sh & echo started",
    "sleep 100 & disown",
])
def test_detach_refused(cmd):
    assert _shell_detach_trap(cmd).startswith("ERROR: don't detach")


@pytest.mark.parametrize("cmd", [
    "make -j4 && make test",
    "ls 2>&1 | head",
    "cmd &> out.log",
    "curl 'http://x/?a=1&echo=2'",
    "echo 'a & b'",
    "git log --oneline || true",
    "python3 -c \"print(1 & 2)\"",
])
def test_plain_commands_pass(cmd):
    assert _shell_detach_trap(cmd) is None


def test_guard_off(monkeypatch):
    monkeypatch.setenv("NX_BG_GUARD", "0")
    assert _shell_detach_trap("nohup x &") is None


def test_fence_ignores_closing_paren_after_devnull(tmp_path, monkeypatch):
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.setattr(st, "PROJECT_ROOT", str(root))
    monkeypatch.setattr(st, "SESSION_HOME", str(tmp_path / ".nx"))
    monkeypatch.setenv("NX_WRITE_FENCE", "1")
    assert _fence.check_bash_write_fence('(ps -eo pid | grep x 2>/dev/null); echo ok') == ""
    assert _fence.check_bash_write_fence('echo "$(ls 2>/dev/null)"') == ""
    assert _fence.check_bash_write_fence("echo hi > /etc/nx-probe").startswith("ERROR: write fence")
