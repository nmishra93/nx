"""Edit-miss recovery hints: zero-match points at the closest real region,
multi-match lists occurrence lines (0.174.1)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")
from nx._edit_tools import _miss_hint, _multi_hint  # noqa: E402

SRC = "import os\n\ndef alpha(x):\n    return x + 1\n\ndef beta(y):\n    return y * 2\n\ndef gamma(z):\n    return z + 1\n"


def test_miss_hint_points_at_closest_region():
    h = _miss_hint(SRC, "def beta(yy):\n    return y * 2")
    assert "lines 6-7" in h and "6: def beta(y):" in h and "old_lines='6-7'" in h


def test_miss_hint_silent_when_nothing_close():
    assert _miss_hint(SRC, "completely unrelated zebra words here") == ""


def test_multi_hint_lists_lines():
    h = _multi_hint(SRC, "return")
    assert "line 4:" in h and "line 7:" in h and "line 10:" in h
