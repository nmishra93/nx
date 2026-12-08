"""The delegated-work ledger — durable sub-agent state across compression folds.

Delegation is the one kind of session state a model-written digest reliably
loses. A `spawn_agent` call and its answer are separated in the transcript by
whatever else the parent did in between (often dozens of turns), and the pair's
only durable form is prose: a `[background sub-agent] job <id>` tool result and,
later, a `[Runtime note: background sub-agent <id> finished …]` injection. Fold
both away and the parent loses the job id it would query, the report path it
would re-read, and — most expensively — whether the answer already arrived. It
re-spawns work that already ran, or waits for an answer that is already in the
digest's own prose.

So the harness writes the facts itself, exactly as it writes the USER TURN LOG
(0.176.0): `DIGEST_DELEGATION_LOG_HEADER` plus one line per job newly present in
the folded region. The block is appended to the digest and survives every later
fold byte-for-byte, because the digest turn is reused append-only (2.4b) and is
never re-summarized.

Two rules make it safe to run on every fold:

  • INPUTS ARE THE FOLDED REGION AND THE PRIOR DIGEST, NEVER LIVE JOB STATE.
    A fold may be computed on a background thread over a message snapshot
    (0.103.5), where `nx._subagent`'s registry describes the state of NOW, not
    of the region being folded — a job that finished after the snapshot would be
    announced as finished inside a digest of a window in which it was still
    running, which is a fabricated fact, and one whose bytes differ from the
    synchronous fold's (breaking the fingerprint check that lets an async fold be
    applied at all). Everything here is read out of the message dicts. The only
    exception is opt-in (`records=`, below) and defaults to nothing.

  • A REPEAT FOLD NEVER RESTATES. `ledger_job_ids()` reads every ledger block the
    prior digest carries, so an id already listed is not listed again; a job
    whose state merely ADVANCED between folds gets a one-line `→` update instead
    of a second full entry. The block therefore costs bytes once per job.
"""
from __future__ import annotations

import re
from typing import Any

from ._prompts import DIGEST_DELEGATION_LOG_HEADER

# A job id as `_subagent._new_job_id()` makes it: monotonic counter + random
# suffix (`agent-3-1a2b3c`). Kept as its own copy rather than imported because
# `_subagent` is the heaviest module in the package and the fold path must not
# pull it in to render a digest; the shape is stable (it is the id the model
# quotes back to `kill_subagent`).
JOB_ID_RE = re.compile(r"\bagent-\d+-[0-9a-f]{4,}\b")

# The three transcript forms a job takes. Producers (all in nx/_subagent.py,
# none of which this module edits):
#   spawn receipt   `_spawn_async` -> "[background sub-agent] job <id>[ (queued)]"
#                                  + "instruction: <first 200 chars>"
#   sync result     `_lean_result` -> "[sub-agent finished|failed|stopped early …]"
#                                  + optional "Full report: <path>"
#   answer note     `_announce…`   -> "[Runtime note: background sub-agent <id>
#                                      finished [exit: DONE] via explicit. Its
#                                      answer: … Full report: <path> …]"
#                                      (also "PARTIAL", "was KILLED", "FAILED",
#                                       "was NOT started — refusal")
_SPAWN_RE = re.compile(r"\[background sub-agent\]\s*job\s+(agent-\d+-[0-9a-f]{4,})"
                       r"(\s*\(queued\))?")
_INSTRUCTION_RE = re.compile(r"^instruction:\s*(.+)$", re.MULTILINE)
# 0.181.2: anchored to the producer's tag prefix. The old pattern matched bare
# prose ("background sub-agent agent-1-… finished"), so an assistant answer or
# orchestrator narration QUOTING a sibling's note fabricated a ledger entry for
# a job this region never spawned — and the ledger is append-only, so the
# phantom persisted. Every real note opens with "[Runtime note: background
# sub-agent <id>" (nx/_subagent.py _announce…).
_NOTE_RE = re.compile(r"\[Runtime note:\s*background sub-agent\s+"
                      r"(agent-\d+-[0-9a-f]{4,})"
                      r"(?:\s+after\s+\d+/\d+\s+turns)?\s+(.*)", re.DOTALL)
_SYNC_RE = re.compile(r"\[sub-agent\s+(finished|failed|stopped early[^\]]*)\]")
_REPORT_RE = re.compile(r"Full report:\s*([^\s—]+)")
_EXIT_RE = re.compile(r"\[exit:\s*([A-Za-z_ ]+?)\]")
# A read of the report is the parent consuming the answer by another route.
_READ_REPORT_RE = re.compile(r"read_file\b[^\n]{0,80}?([\w./-]+\.md)")
# A read_file CALL names its target in `tool_calls[].function.arguments`, not in
# any content, so the paths have to come out of the structured call.
_READ_TOOLS = ("read_file", "read")

# Terminal states, ranked by how much they resolve the job. A repeat fold emits
# an update line only when it can report a HIGHER rank than the prior ledger
# already did, so re-folding a region that still only shows a spawn receipt adds
# nothing. `delivered` (the answer text is in hand) is the only state that ends
# the ledger's interest in a job — a killed or failed job is RESOLVED but still
# has no answer, so it must keep reading as `answer NOT delivered`.
_RANK = {"queued": 0, "running": 1, "refused": 2, "failed": 3, "killed": 3,
         "partial": 4, "finished": 5, "delivered": 6}

# Per-entry cap. Like the user-turn log, this block outlives the turns it
# replaces and is re-sent on every later request, so the question is an excerpt.
LEDGER_ENTRY_CHARS = 200


def _one_line(text: str, limit: int = LEDGER_ENTRY_CHARS) -> str:
    """Whitespace-collapsed, length-clipped excerpt (the digest is re-sent)."""
    s = " ".join(str(text or "").split())
    return (s[:limit - 1] + "…") if len(s) > limit else s


def _note_status(tail: str) -> "tuple[str, str]":
    """(status, exit_state) out of an answer note's prose tail."""
    exit_state = ""
    m = _EXIT_RE.search(tail)
    if m:
        exit_state = m.group(1).strip()
    # Status keywords come from the note's FIXED lead-in only ("finished",
    # "hit its turn/token budget and stopped early", "was KILLED…", "was NOT
    # started…"), not from the delivered answer: a done note's tail includes
    # the child's answer text, and an answer saying "tests failed" must not
    # reclassify a successfully delivered job as failed (0.181.1). The lead-in
    # ends at "Its answer:" / "stopped early —"/ the first sentence break.
    low = tail.lower()
    lead = re.split(r"its answer:|full report:|\.(?:\s|$)", low, maxsplit=1)[0]
    if "was not started" in low:
        return "refused", exit_state
    if "failed" in lead or "error" in lead:
        return "failed", exit_state
    if "killed" in lead:
        return "killed", exit_state
    if "stopped early" in lead or "partial" in lead:
        return "partial", exit_state
    return "finished", exit_state


def _messages_text(msgs: list[dict[str, Any]]) -> list[str]:
    """Every string payload the region carries, in order — content AND tool-call
    arguments.

    A spawn receipt and an answer note are both reachable under either protocol:
    the receipt is `role: "tool"` natively and an `Observation (spawn_agent):`
    block inside a user message under the text dialect; the note is always a
    user-role `[Runtime note: …]`. Assistant turns are scanned too (a
    text-protocol session carries its tool results there), and so are
    `tool_calls` arguments, because "did the parent read the report back?" is
    only visible in the CALL, not in any content. Non-string (list) content is
    flattened.
    """
    out: list[str] = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str) and c:
            out.append(c)
        elif isinstance(c, list):
            joined = "".join(p.get("text", "") for p in c if isinstance(p, dict))
            if joined:
                out.append(joined)
        for call in m.get("tool_calls") or []:
            if isinstance(call, dict):
                args = (call.get("function") or {}).get("arguments")
                if isinstance(args, str) and args:
                    out.append(args)
    return out


def _read_paths(msgs: list[dict[str, Any]]) -> set:
    """Report paths the region shows being read back — the parent consuming an
    answer by the other route (its delivery note may sit in an EARLIER fold).

    Native dialect: a `read_file` tool call, path in its JSON arguments. Text
    dialect: the same call rendered into the assistant's text, so a `read_file
    …<path>.md` mention is matched too."""
    paths: set = set()
    for m in msgs:
        if not isinstance(m, dict):
            continue
        for call in m.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            if fn.get("name") in _READ_TOOLS and isinstance(fn.get("arguments"), str):
                paths.update(re.findall(r"([\w./-]+\.md)", fn["arguments"]))
    for text in _messages_text(msgs):
        paths.update(_READ_REPORT_RE.findall(text))
    return {p for p in paths if p}


def jobs_in_region(msgs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Every delegated job the folded region carries, keyed by job id.

    Each record: {"id", "question", "status", "exit_state", "report",
    "consumed", "rank"}. First mention wins for the question (the spawn receipt
    is the canonical wording of the ask); later mentions only refine status /
    report / consumed. Pure function of `msgs` — no live registry, no clock.
    """
    jobs: dict[str, dict[str, Any]] = {}

    def _touch(job_id: str) -> dict[str, Any]:
        return jobs.setdefault(job_id, {"id": job_id, "question": "", "status": "",
                                        "exit_state": "", "report": "",
                                        "consumed": False, "rank": -1})

    def _set_status(rec: dict[str, Any], status: str,
                    exit_state: str = "") -> None:
        rank = _RANK.get(status, 0)
        if rank >= rec["rank"]:
            rec["status"], rec["rank"] = status, rank
        if exit_state and not rec["exit_state"]:
            rec["exit_state"] = exit_state

    for text in _messages_text(msgs):
        # 1. spawn receipts — the job's birth, and its only question text.
        for m in _SPAWN_RE.finditer(text):
            rec = _touch(m.group(1))
            if not rec["question"]:
                tail = text[m.end():m.end() + 400]
                im = _INSTRUCTION_RE.search(tail)
                if im:
                    rec["question"] = _one_line(im.group(1))
            if not rec["status"]:
                _set_status(rec, "queued" if m.group(2) else "running")
        # 2. answer notes — the delivery, with exit state and report path.
        for m in _NOTE_RE.finditer(text):
            rec = _touch(m.group(1))
            status, exit_state = _note_status(m.group(2) or "")
            _set_status(rec, status, exit_state)
            rm = _REPORT_RE.search(text, m.start())
            if rm and not rec["report"]:
                rec["report"] = rm.group(1)
            if status in ("finished", "partial"):
                # The note IS the delivery: the answer text is now in the
                # transcript. A killed/failed/refused note resolves the job but
                # delivers no answer, so it must not look consumed.
                rec["consumed"] = True
                if rec["rank"] < _RANK["delivered"]:
                    rec["status"], rec["rank"] = "delivered", _RANK["delivered"]
        # 3. synchronous agent results — resolved in the same turn they spawned.
        #    `_lean_result` carries no job id in its tag line; the id is only in
        #    the report path, so a region with a sync result and no receipt gets
        #    an id derived from that filename (and no entry at all if there is
        #    neither, since nothing durable would be lost).
        sm = _SYNC_RE.search(text)
        if sm:
            status = ("failed" if sm.group(1).startswith("failed")
                      else "partial" if sm.group(1).startswith("stopped early")
                      else "finished")
            # 0.181.2: the id comes from the result's report path only.
            # `_lean_result` puts the job id nowhere in its body except the
            # path, and scanning the surrounding text (the old behavior) let a
            # quoted sibling id — or the next message in the same string — be
            # swept into an entry for a job this result is not about.
            rm = _REPORT_RE.search(text, sm.end())
            ids = [_report_job_id(rm.group(1))] if rm else []
            for job_id in ids:
                rec = _touch(job_id)
                if rm and not rec["report"]:
                    rec["report"] = rm.group(1)
                if status in ("finished", "partial"):
                    # The answer arrived AS this tool result: already in hand.
                    _set_status(rec, "delivered")
                    rec["consumed"] = True
                else:
                    _set_status(rec, status)
    # A job whose report file the parent read_file'd later is consumed by that
    # route too (the answer may have arrived in a fold we cannot see).
    read_paths = _read_paths(msgs)
    for rec in jobs.values():
        # Match on the id as well as the recorded path: a read-back may be the
        # only mention of the report file in this region (its delivery note sat
        # in an earlier fold), and the report filename IS the job id.
        if not read_paths:
            break
        if any(rec["id"] in p or (rec["report"] and (rec["report"] in p
                                                     or p in rec["report"]))
               for p in read_paths):
            rec["consumed"] = True
    return jobs


def _report_job_id(path: str) -> str:
    """The job id embedded in a report filename (`<SESSION>/agents/<id>.md`)."""
    name = str(path or "").rsplit("/", 1)[-1]
    m = JOB_ID_RE.search(name)
    return m.group(0) if m else name


def ledger_job_ids(content: str) -> "dict[str, dict[str, Any]]":
    """Prior-ledger state: every job id a digest already carries -> its record.

    Reads EVERY ledger block in the digest (not just the last, as the user-turn
    counter does) because the ledger is append-only across folds and an early
    job's id appears only in an early block. The last status line for an id wins,
    so a `→` update in a later block supersedes the entry it updated. Prose that
    merely quotes a job id outside a ledger block does not count — only text
    after a real `DIGEST_DELEGATION_LOG_HEADER` is scanned, which is also what
    keeps model prose from suppressing a real entry."""
    out: dict[str, dict[str, Any]] = {}
    if not content:
        return out
    blocks = content.split(DIGEST_DELEGATION_LOG_HEADER)[1:]
    for block in blocks:
        for line in block.split("\n"):
            if not line.startswith("- "):
                continue  # blank lines, and anything outside the block
            m = JOB_ID_RE.search(line)
            if not m:
                continue
            job_id = m.group(0)
            # `- <id> (status[/ exit])` for an entry, `- <id> → status` for an
            # update; either way the status is the text between the id and the
            # first ` — ` separator, minus its delimiters.
            body = line[m.end():].split(" — ", 1)[0].strip()
            status = body.strip("() →").split(" / ")[0].strip()
            rm = re.search(r"report: (\S+)", line)
            consumed = "answer delivered" in line
            prev = out.get(job_id, {})
            out[job_id] = {
                "id": job_id,
                "status": status or prev.get("status", ""),
                "report": rm.group(1) if rm else prev.get("report", ""),
                "consumed": bool(consumed or prev.get("consumed")),
                "rank": _RANK.get(status, prev.get("rank", -1)),
            }
    return out


def _format_entry(rec: dict[str, Any], update: bool) -> str:
    """One ledger line: full entry, or a `→` update for an already-listed job."""
    status = rec.get("status") or "unknown"
    if rec.get("exit_state"):
        status = f"{status} / {rec['exit_state']}"
    head = f"- {rec['id']} → {status}" if update else f"- {rec['id']} ({status})"
    parts = [head]
    if not update:
        parts.append(f"asked: {_one_line(rec.get('question') or '(unquoted)')}")
    parts.append(f"report: {rec.get('report') or '(none)'}")
    parts.append("answer delivered" if rec.get("consumed") else "answer NOT delivered")
    return " — ".join(parts)


def delegation_ledger_block(msgs: list[dict[str, Any]],
                            prior_content: str = "",
                            records: "list[dict[str, Any]] | None" = None) -> str:
    """The harness-written DELEGATED WORK LOG for this fold (\"\" when the region
    holds no delegated work, so most digests carry no block at all).

    `msgs` is the folded region ONLY (compress()'s `head`, exactly like
    `_user_turn_log`), and `prior_content` is the prior digest turn's text, used
    to decide what is already on the record. `records` is the single sanctioned
    bridge to `nx._subagent`'s job view: a caller that already holds a plain-data
    snapshot of job dicts ({"id","status","answer"/"report", …}) may pass it to
    sharpen status/report for jobs the region mentions. It is None on every fold
    path by default — the async fold especially must not consult live job state.

    A job already listed in `prior_content` is restated only if this region
    resolves it further (higher rank, or a not-yet-delivered answer now
    delivered), and then as a `→` line, never a second entry."""
    known = ledger_job_ids(prior_content)
    jobs = jobs_in_region(msgs)
    for extra in records or []:
        if not isinstance(extra, dict):
            continue
        job_id = extra.get("id") or extra.get("job_id")
        if not job_id or job_id not in jobs:
            continue  # the region never mentioned it: not this fold's business
        rec = jobs[job_id]
        status = str(extra.get("status") or "")
        rank = _RANK.get(status, -1)
        if rank > rec["rank"]:
            rec["status"], rec["rank"] = status, rank
        if extra.get("report") and not rec["report"]:
            rec["report"] = str(extra["report"])
        if extra.get("answer") or extra.get("consumed"):
            rec["consumed"] = True
    lines: list[str] = []
    for job_id, rec in jobs.items():
        prev = known.get(job_id)
        if prev is None:
            lines.append(_format_entry(rec, update=False))
            continue
        advanced = rec["rank"] > int(prev.get("rank", -1) or -1)
        newly_consumed = bool(rec["consumed"] and not prev.get("consumed"))
        if advanced or newly_consumed:
            lines.append(_format_entry(rec, update=True))
    if not lines:
        return ""
    return f"{DIGEST_DELEGATION_LOG_HEADER}\n" + "\n".join(lines)
