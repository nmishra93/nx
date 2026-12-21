"""The working-state ledger: what the HARNESS knows about the work, kept honest.

Two jobs, one pure scanner:

1. FEEDBACK. A model (glm-class especially) often ends a turn right after an
   edit, or after a check that failed, and says "done". The end state is then
   wrong, the user spots it, and the fix lands on the NEXT turn. `pre_final_note`
   reads the transcript at the moment the model stops and, when the current user
   turn shows edits with no check since (or a failing check nothing has answered,
   or todo items it never closed), returns ONE runtime note that lets the model
   fix it inside the same turn. Fires at most once per unresolved state, never on
   a read-only turn, never for sub-agents.

2. STATE. `work_ledger_block` writes the harness-held facts (files edited, checks
   run and their exit codes, unverified edits, the todo list at fold time) into
   the compaction digest, exactly like the USER TURN LOG and the DELEGATED WORK
   LOG: the model-written summary reliably blurs "which files did I touch / did
   the tests pass", and the harness can state those exactly. After a fold the
   model therefore resumes from facts, not a recollection.

Both read ONLY the message dicts (no live registry, no clock), so they are safe
on the async-fold thread, on a resumed session, and under `nx run` batches.

Plus two tiny live guards that need a call-time seam (`pre_call` / `note_result`):
a one-time speed bump on `memory_write` before any `memory_search` (the duplicate
note failure), and a tree-status note after a commit that leaves files behind.

Everything is off with NX_WORK_LEDGER=0.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from typing import Any

from ._prompts import DIGEST_WORK_LOG_HEADER

_EDIT_TOOLS = ("write_file", "edit_file", "multi_edit", "sed_edit", "delete_file")
_CHECK_TOOLS = ("run_tests", "lint_check")
_EXIT_RE = re.compile(r"\[exit:?\s*(-?\d+)\]")
# A command that only LOOKS at things: running it after an edit verifies nothing.
_INSPECT_RE = re.compile(
    r"^\s*(?:cd\s+\S+\s*&&\s*)?(?:ls|cat|head|tail|wc|grep|rg|find|stat|file|"
    r"echo|pwd|which|type|date|tree|du|df|diff|sort|uniq|cut|awk|sed\s+-n|"
    r"git\s+(?:status|diff|log|show|branch|ls-files|add|commit|stash)|"
    r"sunk\s+(?:status|list|rows|queue|ls)|jq)\b")
_RUNTIME_PREFIX = "[Runtime note:"
_FINAL_MARK = "[Runtime note: before you finish"


def enabled() -> bool:
    return os.environ.get("NX_WORK_LEDGER", "1").strip() not in ("0", "false", "off", "")


# --------------------------------------------------------------------------
# sub-agent failure guard (NX_SUB_FAIL_NOTE, default OFF)

# A failure acknowledgment only counts when a failure word sits NEAR an
# explicit sub/job reference (either order, same sentence) — a bare "error"
# anywhere in the draft must not silence the guard permanently.
_ACK_RE = re.compile(
    r"(?:\bsub[- ]agent\b|\bjob\b)[^.]{0,60}"
    r"(?:\b(?:fail|failed|failure|partial|error|cap(?:ped)?|unable|"
    r"could ?n[o0]t|incomplete|unverified)\b)"
    r"|(?:\b(?:fail|failed|failure|partial|error|cap(?:ped)?)\b)[^.]{0,60}"
    r"(?:\bsub[- ]agent\b|\bjob\b)",
    re.IGNORECASE)


def sub_fail_enabled() -> bool:
    return os.environ.get("NX_SUB_FAIL_NOTE", "0").strip().lower() in ("1", "on", "true")


def _sub_fail_note(registry: list[dict[str, Any]],
                   draft_text: str) -> str | None:
    """The shipped decision, factored for tests: given the session sub-outcome
    registry and the draft final answer text, return the appended note body
    (or None). Marks fired entries acked=True — never nags twice per sub."""
    failed = [e for e in registry
              if isinstance(e, dict) and e.get("failed") and not e.get("acked")]
    if not failed:
        return None
    if _ACK_RE.search(draft_text or ""):
        return None

    ids = ", ".join(str(e.get("job_id") or "?") for e in failed[:5])
    for e in failed:
        try:
            e["acked"] = True
        except Exception:  # noqa: BLE001 — read-only entry, never raise here
            pass
    return (f"{len(failed)} sub-agent(s) ended failed/cap/partial (job ids {ids})"
            " — state explicitly what their parts verified vs unverified before"
            " finishing.")



# --------------------------------------------------------------------------
# transcript scan (pure)

def _text(m: dict[str, Any]) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(p.get("text", "") for p in c if isinstance(p, dict))
    return ""


def _is_real_user(m: dict[str, Any]) -> bool:
    if m.get("role") != "user" or m.get("_digest"):
        return False
    t = _text(m).lstrip()
    return bool(t) and not t.startswith(("[Runtime note", "[Compressed context",
                                          "[Steering note", "Working directory:"))


def _args(call: dict[str, Any]) -> dict[str, Any]:
    raw = (call.get("function") or {}).get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def _paths(a: dict[str, Any]) -> list[str]:
    p = a.get("path")
    if isinstance(p, list):
        return [str(x) for x in p if x]
    return [str(p)] if p else []


def _clip(s: str, n: int = 80) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def scan(msgs: list[dict[str, Any]]) -> dict[str, Any]:
    """Facts in `msgs`, in order. `since_user` marks the index of the last real
    user message so callers can restrict to the current turn."""
    results: dict[str, str] = {}
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "tool":
            results[str(m.get("tool_call_id"))] = _text(m)
    edits: list[tuple[int, str, bool]] = []     # (idx, path, ok)
    checks: list[tuple[int, str, int | None]] = []  # (idx, cmd, exit)
    todos: list[dict[str, Any]] | None = None
    todo_idx = -1
    mem_search = False
    last_user = -1
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        if _is_real_user(m):
            last_user = i
        for call in m.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            name = (call.get("function") or {}).get("name") or ""
            a = _args(call)
            res = results.get(str(call.get("id")), "")
            failed = res.startswith(("ERROR", "DENIED"))
            if name in _EDIT_TOOLS:
                for p in _paths(a):
                    edits.append((i, p, not failed))
            elif name in _CHECK_TOOLS:
                checks.append((i, name + (" " + str(a.get("targets") or "")).rstrip(),
                               1 if failed or re.search(r"\b(FAILED|failed|error)\b", res[:400]) else 0))
            elif name == "run_bash":
                cmd = str(a.get("command") or "")
                if cmd and not _INSPECT_RE.match(cmd) and not res.startswith("DENIED"):
                    mt = _EXIT_RE.search(res[-200:])
                    checks.append((i, cmd, int(mt.group(1)) if mt else None))
            elif name == "memory_search":
                mem_search = True
            elif name == "todo_write":
                t = a.get("todos")
                if isinstance(t, list):
                    todos, todo_idx = [x for x in t if isinstance(x, dict)], i
    return {"edits": edits, "checks": checks, "todos": todos, "todo_idx": todo_idx,
            "mem_search": mem_search, "last_user": last_user}


def _unverified(sc: dict[str, Any], floor: int) -> list[str]:
    """Paths edited (ok) in this window whose newest edit has no check after it."""
    last_check = max((i for i, _c, _e in sc["checks"] if i >= floor), default=-1)
    seen: dict[str, int] = {}
    for i, p, ok in sc["edits"]:
        if ok and i >= floor:
            seen[p] = i
    return [p for p, i in seen.items() if i > last_check]


# --------------------------------------------------------------------------
# 1. pre-final feedback

def pre_final_note(msgs: list[dict[str, Any]]) -> str | None:
    """Runtime-note body (without the prefix) for a turn about to end, or None."""
    # The ledger body is computed only when NX_WORK_LEDGER is on; the
    # NX_SUB_FAIL_NOTE guard rides its own flag, so it is NOT dead when the
    # ledger is disabled. Ledger-on + flag-off stays byte-identical to
    # _pre_final_core.
    body = _pre_final_core(msgs) if enabled() else None
    if sub_fail_enabled():
        sub = _sub_fail_append(msgs)
        if sub:
            body = (body + " " + sub) if body else sub
    return body


def _sub_fail_append(msgs: list[dict[str, Any]]) -> str | None:
    """Failed-sub note body from the session registry, or None. The draft
    final answer is the newest assistant text in `msgs`. Runs under the
    registry lock so acking races a worker-thread append."""
    try:
        from . import _state as _st
        reg = getattr(_st, "_SUB_OUTCOMES", None)
        lock = getattr(_st, "_SUB_OUTCOMES_LOCK", None)
        if reg is None or lock is None:
            return None
        draft = ""
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "assistant":
                draft = _text(m)
                break
        with lock:
            return _sub_fail_note(reg, draft)
    except Exception:  # noqa: BLE001 — never break turn end
        return None


def _pre_final_core(msgs: list[dict[str, Any]]) -> str | None:
    sc = scan(msgs)
    floor = sc["last_user"] + 1
    try:
        from ._procedures import final_gaps
        proc = final_gaps(msgs)
    except Exception:  # noqa: BLE001
        proc = []
    if not any(ok and i >= floor for i, _p, ok in sc["edits"]):
        # read-only / Q&A turn: nothing to verify, but a skipped procedure step still counts
        return ("before you finish: " + " ".join(proc) + " Then give your final answer.") if proc else None
    # already nudged this turn about the same state? (stateless: look for the mark)
    tail = [(_text(m)) for m in msgs[floor:] if isinstance(m, dict) and m.get("role") == "user"]
    fired = sum(1 for t in tail if t.startswith(_FINAL_MARK))
    parts: list[str] = []
    unv = _unverified(sc, floor)
    cur_checks = [c for c in sc["checks"] if c[0] >= floor]
    if unv:
        parts.append("you edited " + ", ".join(_clip(p, 50) for p in unv[:5])
                     + (" …" if len(unv) > 5 else "")
                     + (" and ran nothing after the last edit"
                        if not cur_checks else " after your last check")
                     + " — run the project's own test/lint/run command now (or the file "
                     "itself), or say plainly that you could not verify.")
    elif cur_checks and cur_checks[-1][2] not in (0, None):
        i, cmd, ex = cur_checks[-1]
        parts.append(f"your last check `{_clip(cmd, 60)}` exited {ex} and nothing has "
                     "changed since — fix it, or report the failure as it is.")
    td = sc["todos"]
    if td is not None and sc["todo_idx"] >= floor:
        open_ = [t for t in td if t.get("status") != "done"]
        if open_:
            parts.append(f"your todo list still has {len(open_)} unfinished item(s) ("
                         + "; ".join(_clip(t.get("text", ""), 40) for t in open_[:3])
                         + ") — finish them or mark them done/dropped honestly.")
    parts += proc
    if not parts or fired >= 2:
        return None
    if fired and not unv:  # second reminder only for the verification gap
        return None
    return "before you finish: " + " ".join(parts) + " Then give your final answer."


def final_note_message(body: str) -> str:
    return f"{_RUNTIME_PREFIX} {body}]"


# --------------------------------------------------------------------------
# 2. digest block

def work_ledger_block(head: list[dict[str, Any]], prior_digest: str = "") -> str:
    """Harness-written facts for the region being folded ('' when nothing)."""
    if not enabled():
        return ""
    sc = scan(head)
    lines: list[str] = []
    ed: dict[str, int] = {}
    for _i, p, ok in sc["edits"]:
        if ok:
            ed[p] = ed.get(p, 0) + 1
    if ed:
        items = [f"{p}×{n}" if n > 1 else p for p, n in list(ed.items())[:15]]
        lines.append("files edited: " + ", ".join(items) + (" …" if len(ed) > 15 else ""))
    if sc["checks"]:
        shown = sc["checks"][-6:]
        lines.append("commands/checks run (last %d): " % len(shown) + "; ".join(
            f"`{_clip(c, 60)}` → " + ("exit ?" if e is None else f"exit {e}")
            for _i, c, e in shown))
    unv = _unverified(sc, 0)
    if unv:
        lines.append("edited with no later check in this region: " + ", ".join(unv[:8]))
    if sc["todos"]:
        lines.append("todo at fold: " + "; ".join(
            {"done": "[x] ", "in_progress": "[~] "}.get(t.get("status"), "[ ] ")
            + _clip(t.get("text", ""), 50) for t in sc["todos"][:10]))
    if not lines:
        return ""
    return DIGEST_WORK_LOG_HEADER + "\n" + "\n".join(lines)


# --------------------------------------------------------------------------
# 2b. live state card (drift guard for long autonomous stretches)

_CARD_MARK = "[Runtime note: state card"


def _card_every() -> int:
    try:
        return max(8, int(os.environ.get("NX_STATE_CARD_EVERY", "24")))
    except ValueError:
        return 24


def state_card(msgs: list[dict[str, Any]]) -> str | None:
    """A compact harness-written "where you are" note for a long stretch of
    autonomous work, or None. Fires when >= NX_STATE_CARD_EVERY messages have
    passed since the last real user message / previous card AND there is state
    to report (edits, checks or a todo list). Content is read from the
    transcript only: the request verbatim (clipped), files edited (with the
    unverified ones), the last check and its exit code, the todo list. It
    replaces what a manual persistent TODO file was doing: re-anchoring a model
    that has been heads-down for a dozen calls. Append-only, so cache-safe;
    NX_STATE_CARD=0 disables."""
    if not enabled() or os.environ.get("NX_STATE_CARD", "1").strip() in ("0", "false", "off", ""):
        return None
    sc = scan(msgs)
    last_user = sc["last_user"]
    if last_user < 0:
        return None
    anchor = last_user
    for i in range(len(msgs) - 1, last_user, -1):
        m = msgs[i]
        if isinstance(m, dict) and m.get("role") == "user" and _text(m).startswith(_CARD_MARK):
            anchor = i
            break
    if len(msgs) - anchor < _card_every():
        return None
    floor = last_user + 1
    ed: dict[str, int] = {}
    for i, p, ok in sc["edits"]:
        if ok and i >= floor:
            ed[p] = ed.get(p, 0) + 1
    cur_checks = [c for c in sc["checks"] if c[0] >= floor]
    td = sc["todos"] if (sc["todos"] and sc["todo_idx"] >= floor) else None
    if not (ed or cur_checks or td):
        return None
    parts = [f'request: "{_clip(_text(msgs[last_user]), 240)}"']
    if ed:
        unv = set(_unverified(sc, floor))
        parts.append("edited: " + ", ".join(_clip(p, 40) + ("*" if p in unv else "") for p in list(ed)[:8])
                     + (" (* = no check since)" if unv else ""))
    if cur_checks:
        _i, cmd, ex = cur_checks[-1]
        parts.append(f"last check: `{_clip(cmd, 50)}` → " + ("exit ?" if ex is None else f"exit {ex}"))
    if td:
        parts.append("todo: " + "; ".join(
            {"done": "[x] ", "in_progress": "[~] "}.get(t.get("status"), "[ ] ") + _clip(t.get("text", ""), 40)
            for t in td[:8]))
    return (f"{_CARD_MARK} (auto, from the transcript) — " + " | ".join(parts)
            + ". Continue from the first unfinished step; do not restart or re-read what is listed.]")


# --------------------------------------------------------------------------
# 3. live guards (call-time seam; per-thread, reset per session/task)

_TLS = threading.local()


def reset() -> None:
    _TLS.__dict__.clear()
    try:
        from . import _procedures
        _procedures._TLS.__dict__.clear()
    except Exception:  # noqa: BLE001
        pass


def pre_call(name: str, args: dict[str, Any]) -> str | None:
    """One-time refusal text for a call that is about to repeat a known mistake,
    else None. Never blocks twice: the retried identical call goes through."""
    if not enabled():
        return None
    try:
        from ._procedures import check_call
        held = check_call(name, args)
    except Exception:  # noqa: BLE001
        held = None
    if held:
        return held
    if name == "memory_write" and not getattr(_TLS, "searched", False):
        if not getattr(_TLS, "bumped", False):
            _TLS.bumped = True
            return ("NOT WRITTEN: no memory_search has run this session. Search first "
                    "(memory_search with the topic's keywords) so you UPDATE an existing "
                    "note rather than add a near-duplicate; then repeat this write — "
                    "same name if one exists. (This check fires once.)")
    return None


def note_result(name: str, args: dict[str, Any], result: str) -> str | None:
    """Observe a finished call; return an extra note to append, or None."""
    if not enabled():
        return None
    if name == "memory_search":
        _TLS.searched = True
        return None
    cmd = str(args.get("command") or "")
    committed = name == "git_commit" or (
        name == "run_bash" and re.search(r"\bgit\s+commit\b", cmd))
    if committed and not result.startswith(("ERROR", "DENIED")):
        try:
            out = subprocess.run(["git", "status", "--porcelain"], capture_output=True,
                                 text=True, timeout=5, check=False).stdout.splitlines()
        except Exception:  # noqa: BLE001
            return None
        if out:
            shown = ", ".join(ln[3:] for ln in out[:5])
            return (f"[Runtime note: the tree is not clean after this commit — "
                    f"{len(out)} path(s) left: {shown}. Commit them, add to .gitignore, "
                    "delete them, or state why each is intentionally left.]")
    return None
