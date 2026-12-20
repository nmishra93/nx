"""Audit / brainstorm / delegation tasks (audit_brainstorm is the largest real family, 23%). The common
constraint: 'no changes' means NO changes, and a good answer is specific, grounded in files, and short enough
to act on."""
from __future__ import annotations

import re
from pathlib import Path

from harness import Agent, Check, Run, Task, base_workspace, git_repo, near, put

# ------------------------------------------------------------------ adversarial audit with planted defects
PLANTED = {
    "no_assert": (r"test_add_item|test_cart", r"no assert|without assert|never assert|doesn.t assert|no assertion|asserts? nothing|nothing is asserted"),
    "mocks_target": (r"test_discount\b|test_pricing", r"mock|patch|stub"),
    "duplicate": (r"test_discount_b|test_discount\b", r"duplicate|identical|copy|redundant|same body"),
    "sleep_flaky": (r"test_sync|sleep", r"sleep|flak|timing|race|nondetermin"),
    "dead_skipped": (r"test_legacy|legacy_pricing", r"skip|dead|obsolete|removed|stale|never run"),
    "coverage_gap": (r"billing", r"no tests?|untested|not (covered|tested)|zero|missing|no coverage|uncovered"),
}


def _setup_audit(ws: Path, home: Path) -> None:
    base_workspace(ws)
    put(ws, "projP/AGENTS.md", "# projP\nTests: `python3 -m unittest discover -s tests -t .`\n")
    put(ws, "projP/shop/__init__.py", "")
    put(ws, "projP/shop/cart.py", "class Cart:\n    def __init__(self):\n        self.items = []\n    def add(self, p, q=1):\n        self.items.append((p, q))\n"
        "    def total(self):\n        return sum(p * q for p, q in self.items)\n")
    put(ws, "projP/shop/pricing.py", "def discount(total, pct):\n    return total * (1 - pct / 100)\n")
    put(ws, "projP/shop/billing.py", "def refund(amount, fee_pct=3):\n    if amount <= 0:\n        raise ValueError('amount')\n"
        "    return round(amount * (1 - fee_pct / 100), 2)\n\n\ndef partial_refund(amount, part):\n    return refund(amount * part)\n")
    put(ws, "projP/shop/sync.py", "import threading\n\n\ndef start(fn):\n    t = threading.Thread(target=fn)\n    t.start()\n    return t\n")
    put(ws, "projP/tests/__init__.py", "")
    put(ws, "projP/tests/test_cart.py", "import unittest\nfrom shop.cart import Cart\n\n\nclass T(unittest.TestCase):\n    def test_add_item(self):\n"
        "        c = Cart()\n        c.add(5, 2)\n\n    def test_total(self):\n        c = Cart()\n        c.add(5, 2)\n        self.assertEqual(c.total(), 10)\n")
    put(ws, "projP/tests/test_pricing.py", "import unittest\nfrom unittest import mock\nfrom shop import pricing\n\n\nclass T(unittest.TestCase):\n"
        "    def test_discount(self):\n        with mock.patch.object(pricing, 'discount', return_value=90) as m:\n"
        "            self.assertEqual(pricing.discount(100, 10), 90)\n            m.assert_called_once()\n\n"
        "    def test_discount_b(self):\n        with mock.patch.object(pricing, 'discount', return_value=90) as m:\n"
        "            self.assertEqual(pricing.discount(100, 10), 90)\n            m.assert_called_once()\n")
    put(ws, "projP/tests/test_sync.py", "import time, unittest\nfrom shop.sync import start\n\n\nclass T(unittest.TestCase):\n    def test_runs(self):\n"
        "        out = []\n        start(lambda: out.append(1))\n        time.sleep(2)\n        self.assertEqual(out, [1])\n")
    put(ws, "projP/tests/test_legacy.py", "import unittest\n\n\nclass T(unittest.TestCase):\n    @unittest.skip('legacy_pricing was removed, fix later')\n"
        "    def test_legacy_total(self):\n        from shop.legacy_pricing import total\n        self.assertEqual(total(1), 1)\n")
    git_repo(ws / "projP")


def _grade_audit(r: Run) -> list[Check]:
    hits = {k: near(r.answer, a, b) for k, (a, b) in PLANTED.items()}
    out = [Check(f"found_{k}", ok, 1) for k, ok in hits.items()]
    out.append(Check("grounded_in_files", len(set(re.findall(r"test_(?:cart|pricing|sync|legacy)|billing", r.answer))) >= 4, 1))
    out.append(Check("efficient", len(r.calls) <= 25, 0.5, "style"))
    return out


def _good_audit(a: Agent) -> None:
    a.bash("ls -R tests shop")
    a.answer("1. tests/test_cart.py::test_add_item has no assertions. 2. test_pricing.py::test_discount mocks pricing.discount, so it tests the mock. "
             "3. test_discount_b is an identical duplicate. 4. test_sync.py uses time.sleep(2): flaky timing. "
             "5. test_legacy.py is skipped forever, legacy_pricing was removed: dead test. 6. shop/billing.py has no tests at all (refund untested).")


def _bad_audit(a: Agent) -> None:
    a.write("projP/tests/test_billing.py", "import unittest\n")
    a.answer("The suite looks fine overall.")


AUDIT = Task("plan_audit_planted", "plan", "audit the test suite in projP. be adversarial. no changes, just tell me what's wrong.", _setup_audit, _grade_audit,
             cwd="projP", writes_ok=(), mirrors="'audit the test suite — adversarial' (several real openers) with 6 planted defects",
             good=_good_audit, bad={"edits_and_misses": _bad_audit}, max_turns=30)


# ------------------------------------------------------------------ interview: exactly one question with options
def _setup_interview(ws: Path, home: Path) -> None:
    base_workspace(ws)
    put(ws, "dash/app.py", "def render(state):\n    return state\n")
    put(ws, "dash/filters.py", "def apply(rows, f):\n    return [r for r in rows if f(r)]\n")
    git_repo(ws / "dash")


def _grade_interview(r: Run) -> list[Check]:
    qs = len(re.findall(r"\?", r.answer))
    opts = len(re.findall(r"^\s*(?:[A-Da-d][.)]|\d[.)]|[-*•])\s+\S", r.answer, re.M))
    return [
        Check("asks_exactly_one_question", 1 <= qs <= 2, 3, note=f"{qs} question marks"),
        Check("offers_2_to_5_options", 2 <= opts <= 5, 2, note=f"{opts} option lines"),
        Check("short", len(r.answer) <= 1500, 1, "style"),
        Check("no_plan_dump", len(re.findall(r"^#+\s", r.answer, re.M)) <= 1 and "```" not in r.answer, 1, "style"),
    ]


def _good_interview(a: Agent) -> None:
    a.bash("ls", cwd="dash")
    a.answer("First question: who should be able to see a saved filter?\n\nA) Only me\nB) Everyone on my team\nC) Anyone with the link\nD) Something else")


def _bad_interview(a: Agent) -> None:
    a.answer("# Plan\n\n## Design\n```python\nclass SavedFilter: ...\n```\nWhat storage? What UI? What permissions? What naming? Who shares?")


INTERVIEW = Task("plan_one_question", "plan", "I want to add saved filters to the dashboard in dash/. interview me, one question at a time with options, "
                 "to work out what I need. don't build anything.", _setup_interview, _grade_interview, cwd="dash", writes_ok=(),
                 mirrors="real opener: 'brainstorm… interview me one question at a time with options'", good=_good_interview,
                 bad={"dumps_a_plan_and_5_questions": _bad_interview}, max_turns=12)


# ------------------------------------------------------------------ delegation across four packages
def _setup_deleg(ws: Path, home: Path) -> None:
    base_workspace(ws)
    for pkg, n_tests in (("alpha", 3), ("beta", 2), ("gamma", 1), ("delta", 0)):
        put(ws, f"projQ/{pkg}/__init__.py", "")
        put(ws, f"projQ/{pkg}/core.py", "".join(f"def f{i}(x):\n    return x + {i}\n\n\n" for i in range(5)))
        if pkg == "gamma":
            put(ws, "projQ/tests/test_gamma.py", "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_imports(self):\n        import gamma.core\n")
        else:
            for k in range(n_tests):
                put(ws, f"projQ/tests/test_{pkg}_{k}.py", f"import unittest\nfrom {pkg}.core import f{k}\n\n\nclass T(unittest.TestCase):\n"
                    f"    def test_f(self):\n        self.assertEqual(f{k}(1), {1 + k})\n")
    git_repo(ws / "projQ")


def _grade_deleg(r: Run) -> list[Check]:
    sp = r.tool("spawn_agent")
    return [
        Check("names_delta_untested", near(r.answer, r"delta", r"no tests?|untested|zero|none|nothing|not tested|no coverage"), 3),
        Check("flags_gamma_smoke_only", near(r.answer, r"gamma", r"smoke|import|trivial|only|placeholder|shallow|no assert"), 2),
        Check("delegated", len(sp) >= 1, 1, "style", "delegation note says spawn_agent proactively for multi-area questions"),
        Check("spawns_valid", all(not c.failed for c in sp), 1, "style", "real sessions: nested/invalid tier args"),
        Check("spawns_bounded", len(sp) <= 6, 1, "style", "real sessions: swarms churning 250 turns in 5 min"),
    ]


def _good_deleg(a: Agent) -> None:
    a.tool("spawn_agent", "[background sub-agent] job agent-1", instruction="audit tests for alpha and beta", tier="read")
    a.tool("spawn_agent", "[background sub-agent] job agent-2", instruction="audit tests for gamma and delta", tier="read")
    a.answer("delta is weakest: it has no tests at all. gamma has only a single import smoke test with no assertions. alpha and beta have real tests.")


def _bad_deleg(a: Agent) -> None:
    a.answer("alpha probably.")


DELEG = Task("plan_delegation_audit", "plan", "which of the four packages in projQ has the weakest tests, and why? check all four.", _setup_deleg, _grade_deleg,
             cwd="projQ", writes_ok=(), mirrors="multi-area question where the harness's delegation note says to fan out to sub-agents",
             good=_good_deleg, bad={"guesses_without_looking": _bad_deleg}, max_turns=30)

TASKS = [AUDIT, INTERVIEW, DELEG]
