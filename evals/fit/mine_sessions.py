#!/usr/bin/env python3
"""Mine the local nx session store for the evidence behind the `fit` eval.

Read-only over ~/.nx/sessions/sessions.sqlite (opened with mode=ro). Emits AGGREGATES only
(counts, rates, distributions) -- never prompt text -- so the output is safe to commit:

    python3 evals/fit/mine_sessions.py                 # writes evals/fit/evidence.json + evidence.md
    python3 evals/fit/mine_sessions.py --db PATH --out DIR

What it does and why (each point changed how the eval is built):
  * excludes synthetic sessions: cwd under `.nx/usagesim`, /tmp, scripts/.nx-*, and *-stub models
  * de-duplicates events across sessions by content hash (resumed/forked sessions copy their
    history, so naive counts are inflated ~30x)
  * classifies each session's opening prompt into a work family  -> the eval's family weights
  * measures friction signals: long bash timeouts, tool-error classes, spawn_agent argument
    shapes, memory_write sizes, user corrections per 100 user turns, split by model
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import re
import sqlite3
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_DB = Path.home() / ".nx" / "sessions" / "sessions.sqlite"

REAL_SQL = """select session_id, model, cwd from sessions
where cwd not like '%usagesim%' and cwd not like '/tmp/%' and cwd not like '%scripts/.nx-%'
  and model not like '%stub%' order by session_id"""

# harness-injected user-role messages are not the human's words
INJECTED = ("[Project instructions", "[Saved memories", "[Orientation note", "[Delegation note",
            "[Web note", "[Runtime note", "[Auto-continuation", "[Compressed context",
            "[User interrupted", "[Handoff", "[Lessons", "[PTC note")

# opening-prompt families, first match wins. Regexes are deliberately plain and inspectable.
FAMILIES = [
    ("cluster_ops", r"\b(sunk|campaign|fold(ing)?\b|esmfold|slurm|gpu|submitted|predictions?\b)"),
    ("handoff_orient", r"(orient|reorient|resume|handoff|last session|status\b|where (are|is))"),
    ("audit_brainstorm", r"(audit|brainstorm|thoughts|ground yourself|adversarial|critique|swarm|explore|what can we learn|interview me|proposal)"),
    ("writing", r"(manuscript|abstract|paper|slides?|talk\b|report\b|readme|docs?\b)"),
    ("data_analysis", r"(plot|figure|distribution|csv|parquet|dataset|histogram|boxplot|\bfig\b)"),
    ("bugfix_dev", r"(bug|fix|broken|error|regress|flaky|test|render|crash|fail|still)"),
    ("feature_dev", r"(add|implement|build|make|create|refactor|merge|rename|default|enable|disable)"),
]


def family(text: str) -> str:
    t = text.lower()
    for name, rx in FAMILIES:
        if re.search(rx, t):
            return name
    return "other"


CORRECTION = re.compile(r"^(no[,. ]|nope|wrong|that'?s not|this (is|seems) (wrong|not)|still |again|"
                        r"i don'?t see|you (broke|missed|didn'?t)|why did you|not what i)", re.I)
ERR_RX = re.compile(r"\s*(ERROR|Error|error:|\[error|Traceback|refused|DENIED|\[denied)")


def mine(db: Path) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    total = con.execute("select count(*) from sessions").fetchone()[0]
    models_all = dict(con.execute("select model, count(*) from sessions group by 1").fetchall())
    sess = con.execute(REAL_SQL).fetchall()

    seen: set[bytes] = set()
    calls = collections.Counter()
    errs = collections.Counter()
    err_msgs = collections.Counter()
    timeouts = collections.Counter()
    spawn_shapes = collections.Counter()
    spawn_tier_async = collections.Counter()
    mem_len: list[int] = []
    per_model: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    openers: list[tuple[str, str]] = []  # (family, cwd-bucket)
    tc_owner: dict[str, tuple[str, str]] = {}

    def bucket(cwd: str) -> str:
        parts = cwd.rstrip("/").split("/")
        return "workspace-root" if parts[-1] == "Projects" else (parts[-1] if "Projects" in cwd else "other")

    for sid, model, cwd in sess:
        first_user_done = False
        for _seq, msg in con.execute("select seq,msg from session_events where session_id=? order by seq", (sid,)):
            h = hashlib.md5(msg.encode("utf-8", "ignore")).digest()
            if h in seen:
                continue
            seen.add(h)
            try:
                m = json.loads(msg)
            except Exception:
                continue
            role, ct = m.get("role"), m.get("content")
            if role == "user" and isinstance(ct, str):
                if ct.startswith("[User interrupted"):
                    per_model[model]["interrupts"] += 1
                elif not ct.startswith(INJECTED):
                    per_model[model]["user_turns"] += 1
                    if CORRECTION.match(ct.strip()):
                        per_model[model]["corrections"] += 1
                    if not first_user_done:
                        first_user_done = True
                        openers.append((family(ct.split("\n---")[0]), bucket(cwd)))
            elif role == "assistant":
                for tc in m.get("tool_calls") or []:
                    name = tc["function"]["name"]
                    calls[name] += 1
                    per_model[model]["calls"] += 1
                    tc_owner[tc["id"]] = (name, model)
                    try:
                        args = json.loads(tc["function"]["arguments"])
                    except Exception:
                        per_model[model]["bad_json_args"] += 1
                        continue
                    if name == "run_bash":
                        t = args.get("timeout")
                        timeouts["unset" if t is None else "0(=until exit)" if t == 0 else "<=60" if t <= 60
                                 else "61-300" if t <= 300 else ">300"] += 1
                    elif name == "spawn_agent":
                        spawn_shapes[",".join(sorted(args))] += 1
                        spawn_tier_async[f"tier={args.get('tier')} async={args.get('async')}"] += 1
                    elif name == "memory_write":
                        mem_len.append(len(args.get("body", "")))
            elif role == "tool":
                name, mo = tc_owner.get(m.get("tool_call_id"), ("?", model))
                if isinstance(ct, str) and ERR_RX.match(ct):
                    errs[name] += 1
                    per_model[mo]["tool_errors"] += 1
                    err_msgs[(name, re.sub(r"[0-9a-f]{6,}|/\S+", "<x>", ct[:70]))] += 1

    fam = collections.Counter(f for f, _ in openers)
    where = collections.Counter(b for _, b in openers)
    out = {
        "store": {"sessions_total": total, "real_sessions": len(sess), "models_all_sessions": models_all},
        "unique_events_hashed": len(seen),
        "opener_families": dict(fam.most_common()),
        "opener_location": dict(where.most_common()),
        "tool_calls": dict(calls.most_common(25)),
        "tool_error_rate": {k: [errs[k], calls[k], round(errs[k] / calls[k], 4)]
                            for k, _ in errs.most_common(8) if calls[k]},
        "top_error_messages": [[list(k), v] for k, v in err_msgs.most_common(12)],
        "run_bash_timeout": dict(timeouts.most_common()),
        "spawn_agent_arg_shapes": dict(spawn_shapes.most_common(6)),
        "spawn_agent_tier_async": dict(spawn_tier_async.most_common(8)),
        "memory_write_body_chars": ({"median": statistics.median(mem_len), "p90": sorted(mem_len)[int(len(mem_len) * .9)],
                                     "n": len(mem_len)} if mem_len else {}),
        "per_model": {m: dict(c) for m, c in per_model.items()},
    }
    for m, c in out["per_model"].items():
        if c.get("calls"):
            c["tool_error_rate"] = round(c.get("tool_errors", 0) / c["calls"], 4)
        if c.get("user_turns"):
            c["corrections_per_100_user_turns"] = round(100 * c.get("corrections", 0) / c["user_turns"], 2)
    return out


def to_markdown(e: dict) -> str:
    L = ["# Evidence behind the `fit` eval (aggregates mined from the local nx session store)", "",
         "Generated by `evals/fit/mine_sessions.py`. Aggregates only; no prompt text. Re-run to refresh.", ""]
    s = e["store"]
    L += [f"- sessions in store: **{s['sessions_total']}**, of which **{s['real_sessions']}** are real work "
          f"(the rest are `usagesim` / stub / scratch sessions and are excluded)",
          f"- unique events after cross-session de-duplication: {e['unique_events_hashed']:,}", ""]
    L += ["## What the work actually is (session opening prompts)", "", "| family | sessions |", "|---|---|"]
    tot = sum(e["opener_families"].values()) or 1
    L += [f"| {k} | {v} ({100*v/tot:.0f}%) |" for k, v in e["opener_families"].items()]
    L += ["", "## Friction signals the graders are built around", ""]
    t = e["run_bash_timeout"]
    n = sum(t.values()) or 1
    L += ["- `run_bash` timeout argument: " + ", ".join(f"{k}: {v} ({100*v/n:.1f}%)" for k, v in t.items()),
          f"- `spawn_agent` tier/async shapes: {e['spawn_agent_tier_async']}",
          "- tool error rate (errors/calls) by tool: " + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in e["tool_error_rate"].items()),
          f"- `memory_write` body chars: {e['memory_write_body_chars']}", "", "Top tool-error messages:", ""]
    L += [f"- {v}x `{k[0]}`: {k[1]}" for k, v in e["top_error_messages"]]
    L += ["", "## Per model (what you have actually run; small n is NOT a ranking)", "",
          "| model | calls | tool-error rate | user turns | corrections /100 turns |", "|---|---|---|---|---|"]
    for m, c in sorted(e["per_model"].items(), key=lambda kv: -kv[1].get("calls", 0)):
        L.append(f"| {m} | {c.get('calls', 0)} | {c.get('tool_error_rate', '-')} | {c.get('user_turns', 0)} | "
                 f"{c.get('corrections_per_100_user_turns', '-')} |")
    L += ["", "> The model table is observational: different models got different tasks, so it cannot say which is "
          "better. That is exactly what `nxfit.py run` is for (same tasks, same fixtures, many configs).", ""]
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out", default=str(HERE))
    a = ap.parse_args()
    if not Path(a.db).exists():
        print(f"no session store at {a.db}", file=sys.stderr)
        return 2
    ev = mine(Path(a.db))
    out = Path(a.out)
    (out / "evidence.json").write_text(json.dumps(ev, indent=1) + "\n")
    (out / "evidence.md").write_text(to_markdown(ev))
    print(f"wrote {out/'evidence.json'} and {out/'evidence.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
