"""Workspace procedures: declared "do X before Y" rules, enforced as feedback.

A weaker model (glm-class) reliably skips a workspace's required steps — it
submits without deduping against finished campaigns, reads a whole handoff when
the standard says `brief` first, answers a "delete this" request without looking
for consumers. The rules live in prose (AGENTS.md), the model has read them, and
it still skips the step. This module makes the step checkable.

Rules are data, not code: a JSON file the workspace owns,
`.nx/procedures.json` (found from the cwd upward) or `NX_PROCEDURES=<path>`
(`NX_PROCEDURES=0` disables). A starter is in docs/procedures.example.json.

    {"rules": [
      {"id": "dedupe-before-submit",
       "when":  {"tool": "run_bash", "match": "\\\\bsunk\\\\s+submit\\\\b"},
       "needs": {"match": "\\\\bsunk\\\\s+campaigns\\\\b"},
       "say":   "Dedupe first: run `sunk campaigns` ...",
       "todo":  "Dedupe against finished campaigns"},
      {"id": "consumers-before-refusing", "final": true,
       "request": "delet|remov|purge", "needs": {"match": "grep|rg|registry"},
       "say": "..."}]}

  when     a call that must be preceded by `needs`. If it is not, the call is
           NOT RUN once per user turn and `say` is returned instead; the retry
           goes through (a speed bump, never a wall).
  final    no `when`: the rule is about the whole turn. If the user's request
           matches `request` and the turn ends without `needs`, ONE note goes
           out before the model finishes.
  request  optional regex on the user's message; with `todo`, it seeds the plan.
  scope    "turn" (default: evidence must come from this user turn) or "session".

Both sides read the transcript only (`_work_ledger`'s bound messages), so a
resumed session, a compacted one and a batch task behave the same. Everything is
best-effort: a bad rule file, an unreadable transcript or a regex error means
"no feedback", never a failed call.

Also here: `seed_plan` — the deterministic half of the persistent TODO list. On
the first step of a user turn with no open plan, a list the user wrote out
(3+ numbered/bulleted lines) and any matching rule's `todo` become a synthetic
`todo_write` pair, so the plan exists before the model's first move and rides
every existing mechanism (persistence, compaction pin, state card, pre-final
check).
"""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Any

from . import _state as st

_TLS = threading.local()
_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_LIST_ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(\S.*)$")


def enabled() -> bool:
    return os.environ.get("NX_PROCEDURES", "").strip() not in ("0", "off", "false")


# --------------------------------------------------------------------------
# rule loading

def _rules_path() -> str | None:
    v = os.environ.get("NX_PROCEDURES", "").strip()
    if v:
        p = os.path.expanduser(v)
        return p if os.path.isfile(p) else None
    seen = set()
    start = [os.getcwd(), getattr(st, "PROJECT_ROOT", None) or ""]
    for base in start:
        d = os.path.realpath(base) if base else ""
        for _ in range(8):
            if not d or d in seen:
                break
            seen.add(d)
            cand = os.path.join(d, ".nx", "procedures.json")
            if os.path.isfile(cand):
                return cand
            nd = os.path.dirname(d)
            if nd == d:
                break
            d = nd
    return None


def load_rules() -> list[dict[str, Any]]:
    if not enabled():
        return []
    path = _rules_path()
    if not path:
        return []
    try:
        mt = os.path.getmtime(path)
        hit = _CACHE.get(path)
        if hit and hit[0] == mt:
            return hit[1]
        raw = json.load(open(path, encoding="utf-8"))
        rules = raw.get("rules") if isinstance(raw, dict) else raw
        out = []
        for r in rules or []:
            if not isinstance(r, dict) or not r.get("id") or not r.get("say"):
                continue
            c: dict[str, Any] = dict(r)
            try:
                for k in ("when", "needs"):
                    if isinstance(r.get(k), dict) and r[k].get("match"):
                        c[k] = {"tool": r[k].get("tool"), "rx": re.compile(r[k]["match"], re.I)}
                if r.get("request"):
                    c["request_rx"] = re.compile(r["request"], re.I)
            except re.error:
                continue
            out.append(c)
        _CACHE[path] = (mt, out)
        return out
    except (OSError, ValueError):
        return []


# --------------------------------------------------------------------------
# transcript view

def bind(messages: list[dict[str, Any]]) -> None:
    _TLS.msgs = messages


def _call_text(name: str, args: dict[str, Any]) -> str:
    if name == "run_bash":
        return str(args.get("command") or "")
    try:
        return json.dumps(args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(args)


def _tool_ok(spec: dict[str, Any] | None, name: str) -> bool:
    t = (spec or {}).get("tool")
    return not t or bool(re.fullmatch(str(t), name))


def _calls(msgs: list[dict[str, Any]], floor: int, stop_before: dict[str, Any] | None = None):
    """(msg_idx, name, text) of every call at/after `floor`; when `stop_before`
    = {"name", "args"} is given, the scan ends at the FIRST call equal to it in
    the final assistant message (the call now being executed), so a call never
    counts as its own prerequisite."""
    last_ac = max((i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("tool_calls")), default=-1)
    out = []
    for i in range(max(0, floor), len(msgs)):
        m = msgs[i]
        if not isinstance(m, dict):
            continue
        for call in m.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            from ._work_ledger import _args
            a = _args(call)
            if stop_before is not None and i == last_ac and name == stop_before["name"] and a == stop_before["args"]:
                return out
            out.append((i, name, _call_text(name, a)))
    return out


def _satisfied(rule: dict[str, Any], calls: list[tuple[int, str, str]]) -> bool:
    need = rule.get("needs")
    if not need:
        return True
    return any(_tool_ok(need, n) and need["rx"].search(t) for _i, n, t in calls)


def _floor(rule: dict[str, Any], last_user: int) -> int:
    return 0 if rule.get("scope") == "session" else last_user + 1


# --------------------------------------------------------------------------
# pre-call speed bump

def check_call(name: str, args: dict[str, Any]) -> str | None:
    msgs = getattr(_TLS, "msgs", None)
    if not msgs or not enabled():
        return None
    rules = [r for r in load_rules() if r.get("when")]
    if not rules:
        return None
    from ._work_ledger import scan
    last_user = scan(msgs)["last_user"]
    text = _call_text(name, args)
    fired = _TLS.__dict__.setdefault("fired", set())
    for r in rules:
        w = r["when"]
        m = w["rx"].search(text) if _tool_ok(w, name) else None
        if not m:
            continue
        key = (r["id"], last_user)
        if key in fired:
            continue
        calls = _calls(msgs, _floor(r, last_user), {"name": name, "args": args})
        if _satisfied(r, calls):
            continue
        need = r.get("needs")
        if name == "run_bash" and need and need["rx"].search(text[:m.start()]):
            continue  # chained in the same command: `sunk campaigns && sunk submit`
        fired.add(key)
        return (f"NOT RUN (procedure `{r['id']}`): {r['say']} Do that now, then repeat this call "
                "(this check fires once per request).")
    return None


# --------------------------------------------------------------------------
# pre-final gaps

def final_gaps(msgs: list[dict[str, Any]]) -> list[str]:
    """Procedure notes (text) for a turn that is about to end; each rule at most
    once per user turn (stateless: a prior note carrying its tag suppresses it)."""
    if not enabled():
        return []
    rules = load_rules()
    if not rules:
        return []
    from ._work_ledger import scan, _text, _is_real_user
    last_user = scan(msgs)["last_user"]
    if last_user < 0:
        return []
    req = _text(msgs[last_user])
    said = "\n".join(_text(m) for m in msgs[last_user + 1:]
                     if isinstance(m, dict) and m.get("role") == "user" and not _is_real_user(m))
    out = []
    for r in rules:
        tag = f"(procedure {r['id']})"
        if tag in said:
            continue
        calls = _calls(msgs, _floor(r, last_user))
        if r.get("when"):
            did = [t for _i, n, t in calls if _tool_ok(r["when"], n) and r["when"]["rx"].search(t)]
            if not did or _satisfied(r, calls):
                continue
            out.append(f"{tag} you ran an action that needs a prior step you skipped — {r['say']} "
                       "Do it now, or tell the user plainly that it was not done.")
        elif r.get("final") and r.get("request_rx") and r["request_rx"].search(req):
            if _satisfied(r, calls):
                continue
            out.append(f"{tag} {r['say']}")
    return out


# --------------------------------------------------------------------------
# plan seeding

def _plan_items(request: str) -> list[str]:
    items = [m.group(1).strip() for ln in request.splitlines() if (m := _LIST_ITEM.match(ln))]
    return items if len(items) >= 3 else []


def seed_plan(messages: list[dict[str, Any]]) -> bool:
    """On the first step of a user turn, seed the plan when none is open. True if seeded."""
    if os.environ.get("NX_PLAN_SEED", "1").strip() in ("0", "off", "false"):
        return False
    try:
        from ._work_ledger import _is_real_user, _text
        if not messages or not _is_real_user(messages[-1]):
            return False
        open_ = [t for t in (st._TODOS or []) if t.get("status") != "done"]
        if open_:
            return False
        req = _text(messages[-1])
        listed = _plan_items(req)
        steps = [str(r["todo"]) for r in load_rules()
                 if r.get("todo") and r.get("request_rx") and r["request_rx"].search(req)]
        if not listed and not steps:
            return False
        items = list(listed)
        for t in steps:
            if t not in items:
                items.insert(0, t) if not listed else items.append(t)
        if not listed:
            # Rule steps alone would read as the WHOLE task (a one-item "dedupe" plan was ticked off and reported
            # as done without the submit): anchor them to the actual request and the report.
            clip = " ".join(req.split())
            items += [f"Do the requested work: {clip[:90]}", "Report what was done and what was not"]
        todos = [{"text": t[:140], "status": "in_progress" if i == 0 else "pending"} for i, t in enumerate(items[:12])]
        from ._todo import todo_write, render_todos
        todo_write(todos)
        cid = f"nxseed-{len(messages)}"
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": cid, "type": "function", "function": {
                "name": "todo_write", "arguments": json.dumps({"todos": todos})}}]})
        messages.append({"role": "tool", "tool_call_id": cid,
                         "content": render_todos(todos) + "\n[plan seeded by the harness from the request"
                                    " — keep it current with todo_write]"})
        return True
    except Exception:  # noqa: BLE001 — seeding is best-effort
        return False
