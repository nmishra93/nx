"""0.180.0 — the delegated-work ledger (nx/_delegation_ledger).

The harness-appended DELEGATED WORK LOG is the compression-time record of
sub-agent work: which jobs were in the folded region, what each was asked, how
each ended, where its report is, and whether its answer had been delivered.
Covered here:

  - detection out of the folded region's own text (spawn receipt, answer note,
    synchronous result) under BOTH delivery dialects — native `role:"tool"` and
    the text-protocol `Observation (…)` carrier;
  - pure-function discipline: nothing reads nx._subagent's live registry, so a
    fold computed over a snapshot says what the REGION said;
  - dedupe/continuation: `ledger_job_ids` re-reads every ledger block a digest
    carries, so a repeat fold restates a job only when it knows more;
  - machine classification: a digest turn / a ledger block riding mid-transcript
    is not a human turn (USER TURN LOG), and is not a satellite either (it must
    stay searchable).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("NX_ENV_FILE", "/dev/null")

import pytest  # noqa: E402

from nx import _prompts as P  # noqa: E402
from nx._delegation_ledger import (  # noqa: E402
    DIGEST_DELEGATION_LOG_HEADER, _note_status, delegation_ledger_block,
    jobs_in_region, ledger_job_ids,
)


def test_the_header_constant_is_shared_and_exact():
    """The header is load-bearing for dedupe across folds (and is what
    _prefix.MACHINE_LOG_MARKERS matches), so the helper must use the ONE constant
    _prompts owns — byte-identical, in the same exact style as the turn log."""
    assert DIGEST_DELEGATION_LOG_HEADER is P.DIGEST_DELEGATION_LOG_HEADER
    assert P.DIGEST_DELEGATION_LOG_HEADER == (
        "--- DELEGATED WORK LOG (verbatim, harness-generated; "
        "do not restate) ---")
    assert P.DIGEST_DELEGATION_LOG_HEADER != P.DIGEST_USER_LOG_HEADER
    from nx._prefix import MACHINE_LOG_MARKERS
    assert P.DIGEST_DELEGATION_LOG_HEADER in MACHINE_LOG_MARKERS
    assert P.DIGEST_USER_LOG_HEADER in MACHINE_LOG_MARKERS

SPAWN = ("[background sub-agent] job agent-7-1a2b3c\n"
         "instruction: audit the compression paths for digest-shape drift\n"
         "The agent is running in the background; continue other work in the "
         "meantime.")
NOTE_DONE = ("[Runtime note: background sub-agent agent-7-1a2b3c after 12/250 "
             "turns finished [exit: DONE] via explicit. Its answer:\nFound 3 "
             "drifts.\nFull report: /tmp/nx/agents/agent-7-1a2b3c.md — "
             "read_file it for the rest.]")
NOTE_KILLED = ("[Runtime note: background sub-agent agent-8-deadbeef after "
               "3/250 turns was KILLED by the parent (kill_subagent).]")
SPAWN_8 = ("[background sub-agent] job agent-8-deadbeef\n"
           "instruction: re-run the flaky suite until it goes green")
SYNC_RESULT = ("[sub-agent finished]\nWired the ledger into compress().\n"
               "Full report: /tmp/nx/agents/agent-9-cafe01.md — read_file it "
               "for the rest.")


def _tool(content):
    return {"role": "tool", "tool_call_id": "c1", "content": content}


def _obs(content):
    """The same bytes as a text-protocol tool result (user-role carrier)."""
    return {"role": "user", "content": "Observation (spawn_agent): " + content}


def test_first_fold_lists_the_jobs_the_region_carries():
    region = [
        {"role": "user", "content": "fold the compression paths"},
        {"role": "assistant", "content": "delegating", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "spawn_agent",
                          "arguments": '{"instruction": "audit drift", '
                                       '"async": true}'}}]},
        _tool(SPAWN),
        {"role": "assistant", "content": "meanwhile, reading _compress.py"},
        {"role": "user", "content": NOTE_DONE},
    ]
    block = delegation_ledger_block(region)
    assert block.startswith(DIGEST_DELEGATION_LOG_HEADER + "\n")
    lines = block.split("\n")[1:]
    assert len(lines) == 1, block
    line = lines[0]
    assert "agent-7-1a2b3c" in line, line
    # status comes out of the ANSWER NOTE, not the spawn receipt
    assert "delivered" in line, line
    assert "answer delivered" in line, line
    assert "report: /tmp/nx/agents/agent-7-1a2b3c.md" in line, line
    assert "audit the compression paths" in line, line


def test_text_protocol_carrier_is_read_like_a_tool_message():
    """A text-protocol session has no role:"tool"; the same receipt rides a
    user-role Observation block. A ledger that missed it would silently drop
    every delegated job in that dialect."""
    native = delegation_ledger_block([_tool(SPAWN), {"role": "user",
                                                     "content": NOTE_DONE}])
    textproto = delegation_ledger_block([_obs(SPAWN),
                                         {"role": "user", "content": NOTE_DONE}])
    assert native == textproto, f"{native}\n!=\n{textproto}"
    assert "agent-7-1a2b3c" in native


def test_a_runaway_job_is_recorded_as_unanswered():
    """The failure mode the ledger exists to prevent: a spawn whose answer had
    NOT arrived when the fold cut. Losing it means waiting forever."""
    region = [{"role": "tool", "content": SPAWN}]
    block = delegation_ledger_block(region)
    assert "(running)" in block, block
    assert "answer NOT delivered" in block, block


def test_queued_and_killed_and_sync_states():
    queued = _tool("[background sub-agent] job agent-1-aaaa01 (queued)\n"
                   "instruction: wait for a semaphore slot")
    block = delegation_ledger_block([queued, _tool(SPAWN_8),
                                     {"role": "user", "content": NOTE_KILLED}])
    assert "agent-1-aaaa01 (queued)" in block, block
    assert "agent-8-deadbeef (killed)" in block, block
    # killed by the parent: resolved, but STILL no answer delivered
    assert "answer NOT delivered" in block, block
    sync = delegation_ledger_block([{"role": "tool", "content": SYNC_RESULT}])
    assert "agent-9-cafe01 (delivered)" in sync, sync
    assert "report: /tmp/nx/agents/agent-9-cafe01.md" in sync, sync


def test_done_note_with_failure_words_in_answer_stays_delivered():
    """0.181.1: _note_status must read the note's FIXED lead-in, not the
    delivered answer text — an answer that says "tests failed" must not
    reclassify a successfully delivered job, or the ledger records
    "answer NOT delivered" and the parent re-spawns finished work."""
    note = ("[Runtime note: background sub-agent agent-2-ffff02 after 5/100 "
            "turns finished. Its answer:\nRan the sweep; 3 tests failed, the "
            "root cause is X.\nFull report: /tmp/nx/agents/agent-2-ffff02.md "
            "— read_file it for the rest.]")
    block = delegation_ledger_block([{"role": "user", "content": note}])
    assert "agent-2-ffff02 (delivered)" in block, block
    assert "answer delivered" in block, block
    assert "failed" not in block.split("\n")[1], block


def test_note_status_lead_in_classification():
    """The five exit shapes classify off the lead-in alone (0.181.1)."""
    assert _note_status("agent finished. Its answer:\nwe failed there")[0] \
        == "finished"
    assert _note_status("agent was KILLED by the parent")[0] == "killed"
    assert _note_status("agent FAILED: api timeout")[0] == "failed"
    assert _note_status("agent hit its turn/token budget and stopped early "
                        "— PARTIAL")[0] == "partial"
    assert _note_status("agent was NOT started — refusal")[0] == "refused"


def test_quoted_note_in_assistant_prose_fabricates_nothing():
    """0.181.2: _NOTE_RE is anchored to the real producer tag
    ("[Runtime note: background sub-agent <id>"); bare prose quoting a
    sibling's note must not create a ledger entry — the ledger is
    append-only, so a phantom would persist forever."""
    prose = ("The note said: background sub-agent agent-9-aaaa09 finished "
             "and everything passed. Full report: /tmp/x/agent-9-aaaa09.md")
    assert jobs_in_region([{"role": "assistant", "content": prose}]) == {}
    real = ("[Runtime note: background sub-agent agent-9-aaaa09 after 3/100 "
            "turns finished. Its answer:\nok.\nFull report: "
            "/tmp/nx/agents/agent-9-aaaa09.md]")
    recs = jobs_in_region([{"role": "user", "content": real}])
    assert recs["agent-9-aaaa09"]["status"] == "delivered", recs


def test_sync_result_ids_come_from_its_report_path_only():
    """0.181.2: a sync result's job id derives from its report path — the
    only place _lean_result puts the id. Prose in the same text quoting a
    sibling id must not be swept into an entry."""
    sync = ("[sub-agent finished]\nAnswer in hand.\n"
            "Full report: /tmp/nx/agents/agent-5-bbbb05.md\n\n"
            "( prose quoting agent-7-cccc07 )")
    recs = jobs_in_region([{"role": "tool", "content": sync}])
    assert set(recs) == {"agent-5-bbbb05"}, recs
    # no report path -> no entry at all (nothing durable would be lost)
    bare = "[sub-agent finished]\nprose mentioning agent-8-eeee08 only."
    assert jobs_in_region([{"role": "tool", "content": bare}]) == {}


def test_report_read_back_counts_as_consumed():
    """An answer that arrived in an EARLIER fold (so this region only shows the
    report being read) must not look pending — that is the re-spawn trigger."""
    region = [_tool(SPAWN), {"role": "assistant", "content": "rereading",
                             "tool_calls": [
        {"id": "c9", "type": "function", "function": {
            "name": "read_file",
            "arguments": '{"path": "/tmp/nx/agents/agent-7-1a2b3c.md"}'}}]}]
    rec = jobs_in_region(region)["agent-7-1a2b3c"]
    assert rec["consumed"] is True, rec
    assert "answer delivered" in delegation_ledger_block(region)


def test_repeat_fold_restates_nothing_and_updates_only_what_advanced():
    region1 = [_tool(SPAWN)]
    first = delegation_ledger_block(region1)
    assert "agent-7-1a2b3c (running)" in first
    # fold 2: the SAME job, now answered, is re-folding a region that still
    # carries its receipt (its answer note landed after the first cut).
    digest = f"[Compressed context — 9 earlier turns summarized; …]\n{first}"
    region2 = [_tool(SPAWN), {"role": "user", "content": NOTE_DONE}]
    second = delegation_ledger_block(region2, digest)
    assert second, "a real advance still gets a line"
    assert "\n- agent-7-1a2b3c → " in second, second
    assert "asked:" not in second, "an update never re-prints the entry"
    # fold 3: nothing new to say about it — the block vanishes rather than
    # re-listing jobs the digest already carries.
    third = delegation_ledger_block(region2, digest + "\n\n" + second)
    assert third == "", third


def test_dedupe_scans_every_earlier_ledger_block():
    """Append-only digests carry one ledger block per fold; a job first listed
    in block 1 must still be known at fold 4."""
    b1 = delegation_ledger_block([_tool(SPAWN)])
    b2 = delegation_ledger_block([_tool(SPAWN_8),
                                  {"role": "user", "content": NOTE_KILLED}])
    digest = "…\n" + b1 + "\n\n" + b2
    known = ledger_job_ids(digest)
    assert set(known) == {"agent-7-1a2b3c", "agent-8-deadbeef"}, known
    assert known["agent-8-deadbeef"]["status"] == "killed"
    # re-folding material that only mentions the OLD job emits nothing
    assert delegation_ledger_block([_tool(SPAWN)], digest) == ""


def test_model_prose_quoting_a_job_id_does_not_suppress_an_entry():
    """The scanner reads only text after a real header, so a digest body that
    quotes an id (or even the header wording in prose) cannot hide a job."""
    digest = ("Summary:\nThe agent agent-7-1a2b3c was mentioned in prose.\n"
              "--- DELEGATED WORK LOG (verbatim, harness-generated; do not "
              "restate) --- never mind, that was prose, not a block")
    assert ledger_job_ids(digest) == {}, ledger_job_ids(digest)
    block = delegation_ledger_block([_tool(SPAWN)], digest)
    assert "agent-7-1a2b3c" in block


def test_region_with_no_delegation_writes_no_block():
    region = [{"role": "user", "content": "do the thing"},
              {"role": "assistant", "content": "done"}]
    assert delegation_ledger_block(region) == ""
    assert jobs_in_region(region) == {}


def test_no_live_registry_reads_at_fold_time(monkeypatch):
    """The async fold runs over a SNAPSHOT on a background thread, where the
    live job registry describes NOW, not the folded window. The ledger must not
    consult it — a status that differs from the synchronous fold's would both
    fabricate a fact and change the digest's bytes, which alone makes
    _collect_async_fold discard the fold."""
    import nx._subagent as sa

    def _boom(*a, **k):
        raise AssertionError("the fold must not read live job state")

    for name in ("list_async_agents", "spawn_agent_job", "kill_subagent"):
        monkeypatch.setattr(sa, name, _boom)
    # the registry itself is off-limits too
    monkeypatch.setattr(sa, "_ASYNC_AGENTS", _BoomDict())
    block = delegation_ledger_block([_tool(SPAWN),
                                     {"role": "user", "content": NOTE_DONE}])
    assert "agent-7-1a2b3c" in block


class _BoomDict(dict):
    def values(self):  # pragma: no cover - only reached on a violation
        raise AssertionError("the fold must not read live job state")


def test_records_argument_is_opt_in_and_region_scoped():
    """`records=` is the only bridge to the job view, for callers that already
    hold a plain snapshot. It sharpens jobs the REGION mentioned and never
    invents one it did not."""
    region = [_tool(SPAWN)]
    block = delegation_ledger_block(region, records=[
        {"id": "agent-7-1a2b3c", "status": "finished", "answer": "3 drifts",
         "report": "/tmp/nx/agents/agent-7-1a2b3c.md"},
        {"id": "agent-99-ffffff", "status": "finished"},
    ])
    assert "(finished)" in block, block
    assert "answer delivered" in block, block
    assert "agent-99-ffffff" not in block, block
    assert delegation_ledger_block(region) != block, "opt-in really is opt-in"


def test_resume_redetects_a_ledger_written_by_an_older_nx():
    """A resumed session has no `_digest` key and no in-RAM job records: the
    ledger has to be readable straight out of the digest text."""
    saved = ("[Compressed context — 40 earlier turns summarized; last 3 turns "
             "kept verbatim]\nSummary:\n…"
             "\n\n" + DIGEST_DELEGATION_LOG_HEADER + "\n"
             "- agent-7-1a2b3c (running) — asked: audit drift — "
             "report: (none) — answer NOT delivered")
    known = ledger_job_ids(saved)
    assert list(known) == ["agent-7-1a2b3c"], known
    assert known["agent-7-1a2b3c"]["consumed"] is False
    # a fresh fold over new material still lists the NEW job, and does not
    # repeat the one the resumed digest already carries
    block = delegation_ledger_block([_tool(SPAWN), _tool(SPAWN_8)], saved)
    assert "agent-8-deadbeef" in block, block
    assert "agent-7-1a2b3c" not in block, block


def test_ledger_block_is_machine_but_not_satellite():
    """Classification contract: the block must never be attributed to the human
    (it would otherwise be quoted inside the USER TURN LOG of the next fold),
    and must never be treated as a satellite (it would drop out of FTS search
    and the /memory distiller, like a tool result would)."""
    from nx._prefix import (is_machine_log_block, is_machine_user_message,
                            is_satellite_message)
    block = delegation_ledger_block([_tool(SPAWN)])
    as_msg = {"role": "user", "content": block}
    assert is_machine_user_message(as_msg) and is_machine_log_block(as_msg)
    assert not is_satellite_message(as_msg), "must stay searchable"
    # a digest turn mid-transcript (resumed/merged session) is machinery too
    digest_msg = {"role": "user",
                  "content": "[Compressed context — 9 earlier turns "
                             "summarized; last 2 turns kept verbatim]\n" + block}
    assert is_machine_user_message(digest_msg)
    assert not is_satellite_message(digest_msg)
    # the human's own turn stays human, even when it quotes the header
    assert not is_machine_user_message(
        {"role": "user", "content": "paste the "
         "--- DELEGATED WORK LOG (verbatim, harness-generated; do not restate) "
         "--- again"})
    assert not is_machine_log_block({"role": "assistant", "content": block})
    assert not is_machine_log_block("not a dict")
    assert not is_machine_log_block({"role": "user", "content": None})


def test_entry_shape_is_one_line_and_clipped():
    """The block is re-sent on every later request, so each job costs exactly
    one clipped line (same rule as the user-turn log)."""
    long_instr = "x" * 900
    region = [{"role": "tool", "content":
               "[background sub-agent] job agent-2-beef01\ninstruction: "
               + long_instr}]
    block = delegation_ledger_block(region)
    assert len(block.split("\n")) == 2, block
    assert len(block) < 400, block
    assert "… — report:" in block, f"question must be clipped: {block[-60:]}"


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
