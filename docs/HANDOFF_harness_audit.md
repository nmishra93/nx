---
handoff: 1
project: nx
slug: harness_audit
title: "Harness audit: flash-model failure modes"
status: blocked
owner: agent
created: 2026-11-20
touched: 2026-11-20
last_editor: agent
branch: "main"
head: "9736269"
blocked_on: "needs on-premise access to the open flash models (glm-5.3-flash, qwen3.8-flash-next) to measure anything"
read_first:
  - docs/HANDOFF_harness_audit.md
decisions_locked:
  - "audit verdict: architecture is sound; gains are in flash-model failure handling and in measuring task success"
  - "do the eval harness BEFORE the sub-agent budget work and the nudge ablations, so each change can be measured"
needs_human:
  - "run on-premise with the flash models; supply real tasks (or point at repos) for the eval corpus"
results:
  - {path: ~/.nx/sessions/sessions.sqlite, what: "1113 sessions, mostly glm-5.3-flash; source of every number below", evidence: measured}
next:
  - "#4 build a task-success eval: 30-50 real tasks with pass/fail checks, N>=3 runs per model, track pass rate / turns / tokens"
  - "#2 repeat-failure escalation: escalate after 2-3 identical failing calls; allow delete_file of session-created tmp files; git_commit skips/reports ignored paths; add glm `</arg_value><arg_key>` variant to nx/_argsalvage.py"
  - "#3 sub-agent budget: find out why ~46% of async sub-agents hit the turn cap; return structured partial findings; maybe a wrap-up nudge at ~80% of budget"
  - "#5 nudge audit: ablate nudges (start with the 'read many files without sub-agents' one) against the eval"
  - "#6 remainder: shrink the 93 globals in nx/_state.py; prune/document the NX_* surface"
  - "measure #1: compare edit-error rate against the baseline below"
---

## Start here

Goal: measure, then fix, how nx handles flash-class models. Needs the models, so do this on-premise.

1. Build the eval corpus (item #4) first; nothing else can be shown to help without it.
2. Re-run the session mining (below) on fresh sessions to check whether the 0.174.1 edit hints cut the edit-error rate.
3. Then items #2, #3, #5 in that order.

Do not redo the audit. Do not trust the counts as per-session rates (see Pitfalls).

## State

Shipped (0.174.1, commit 9736269): zero-match edit errors show the closest real region with line numbers and an `old_lines` suggestion; multi-match errors list occurrence lines (`nx/_edit_tools.py`, `tests/test_edit_hints.py`). Ruff now excludes `build` and `bench_res` (the 384 errors were all there). Suite 3128 passed, ruff clean, ty 55 diagnostics unchanged.

Not measured: the effect of the edit hints. Nothing has run against a live model since.

## Baseline (104 glm-5.3-flash sessions, >10 msgs; ~537k turns, ~515k tool calls)

- edit misses: 4977 zero-match vs 667 multi-match; multi_edit fails 20%, edit_file 5.6%; model switched tools after 88% of misses.
- async sub-agents: 1933 finished, 1828 hit turn cap, 325 failed.
- spawn_agent glm leak (`implement</arg_value><arg_key>instruction`): 460 identical failures in 2 sessions; salvage and breaker did not stop it.
- delete_file write-fence on /tmp: 397; git_commit on gitignored paths: 338; consecutive identical calls: 2910.
- nudges: "read many files without sub-agents" 3458 times; empty-response recovery 888. Effect unknown.
- throughput bench (`bench_res/bench_v2.py`) measures speed/tokens/RSS only, not task success.

## Pitfalls

- Counts are dominated by a few very long sessions (p90 is 5865 messages); compute per-session rates before drawing conclusions.
- Sub-agent cap counts come from runtime-note text and may double-count; verify against agent logs.
- `wait_background` "errors" in the mining were just non-zero exit codes of the waited command, not tool failures.
- The mining scripts were scratch and are not in the repo; rewrite them (query `session_events`, parse `role`/`tool_calls`/`tool` content).
