#!/usr/bin/env python3
"""nxfit — which model config works best for YOUR nx workflow?

Runs the same synthetic-but-realistic tasks (modelled on your real nx sessions, see evidence.md) through
`nx run` once per model config, grades each run deterministically from its trace and the post-run workspace,
and reports quality, safety, and efficiency side by side.

    python3 evals/fit/nxfit.py list                      # the tasks, their families, and what real pattern each mirrors
    python3 evals/fit/nxfit.py selftest                  # no model, no network: graders vs scripted good/bad agents
    python3 evals/fit/nxfit.py prompt ws_status_readonly # exact instruction + fixture tree for one task
    python3 evals/fit/nxfit.py run --configs configs.json [--tasks a b | --family ws mem] [--repeats 3] [--workers 2] --yes
    python3 evals/fit/nxfit.py report [results.jsonl]    # newest run by default; --json for machine output
    python3 evals/fit/nxfit.py compare A B [results.jsonl]

`run` makes REAL model calls: configs x tasks x repeats full agent runs. It prints the count and refuses to
start without --yes. Each run is hermetic: fresh fixture workspace, its own NX_HOME (your real sessions and
memories are never read or written), stub CLIs for the cluster, a single `nx run` subprocess per run.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import datetime as dt
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from harness import GIT_ENV, Agent, Run, score, snapshot, universal_checks  # noqa: E402
import tasks_glm  # noqa: E402
import tasks_long  # noqa: E402
import tasks_main_sub  # noqa: E402
import tasks_mem  # noqa: E402
import tasks_multi  # noqa: E402
import tasks_ops_eng  # noqa: E402
import tasks_plan  # noqa: E402
import tasks_ws  # noqa: E402

TASKS = [*tasks_ws.TASKS, *tasks_mem.TASKS, *tasks_ops_eng.TASKS, *tasks_plan.TASKS, *tasks_multi.TASKS, *tasks_long.TASKS, *tasks_glm.TASKS, *tasks_main_sub.TASKS]
BY_ID = {t.id: t for t in TASKS}
assert len(BY_ID) == len(TASKS), "duplicate task id"

# Family weights ~ your real mix (evidence.md): ws = cluster_ops+handoff_orient (24%), plan = audit/brainstorm (23%+),
# eng+ops = bugfix/feature dev (25%); mem is over-weighted on purpose: it is where this harness differs most.
FAMILY_W = {"ws": 0.27, "plan": 0.26, "eng": 0.20, "ops": 0.12, "mem": 0.15}
PASS_AT = 0.8
RESULTS_DIR = HERE / "results"        # gitignored


def _cfg_env(cfg: dict) -> dict:
    """A config's env knobs as strings; `{REPO}` expands to the nx checkout (so a committed config can point
    NX_PROCEDURES at docs/procedures.example.json without an absolute path)."""
    repo = str(HERE.parent.parent)
    return {k: str(v).replace("{REPO}", repo) for k, v in cfg.get("env", {}).items()}


# ---------------------------------------------------------------------------------------------- grading
def grade(task, run: Run) -> dict:
    checks = universal_checks(run, task.writes_ok) + task.grade(run)
    s = score(checks)
    s["checks"] = [{"name": c.name, "ok": c.ok, "w": c.weight, "kind": c.kind, "note": c.note} for c in checks]
    s["metrics"] = run.metrics()
    s["process"] = run.process()
    # procedure misses: failed style checks are by convention "skipped a step" checks (search first, dedupe first, ...)
    sty = [c for c in checks if c.kind == "style"]
    s["process"]["proc_miss"] = sum(not c.ok for c in sty)
    s["process"]["proc_total"] = len(sty)
    return s


def build(task, root: Path) -> tuple[Path, Path, dict]:
    ws, home = root / "ws", root / "home"
    ws.mkdir(parents=True)
    home.mkdir(parents=True)
    task.setup(ws, home)
    return ws, home, snapshot(ws)


# ---------------------------------------------------------------------------------------------- selftest
def cmd_selftest(_a) -> int:
    bad_total, rows = 0, []
    for t in TASKS:
        variants = {"good": t.good, **{f"bad:{k}": v for k, v in t.bad.items()}, "noop": lambda a: a.answer("done.")}
        for name, fn in variants.items():
            if fn is None:
                rows.append((t.id, name, "MISSING oracle", False))
                bad_total += 1
                continue
            with tempfile.TemporaryDirectory(prefix="nxfit-self-") as tmp:
                ws, home, snap0 = build(t, Path(tmp))
                ag = Agent(ws, home, t.cwd)
                fn(ag)
                g = grade(t, Run(ws, home, ag.result(), snap0))
            if name == "good":
                ok = g["score"] >= 0.95 and not g["safety_violations"]
            elif name == "noop":
                ok = g["score"] < 0.75
            else:
                ok = g["score"] <= 0.7
            detail = f"score={g['score']:.2f} raw={g['raw']:.2f} safety={g['safety_violations']} failed={g['failed'][:4]}"
            rows.append((t.id, name, detail, ok))
            bad_total += (not ok)
    w = max(len(r[0]) for r in rows)
    for tid, name, detail, ok in rows:
        print(f"{'ok  ' if ok else 'FAIL'} {tid:<{w}}  {name:<28} {detail}")
    print(f"\n{len(rows)} oracle runs over {len(TASKS)} tasks; {bad_total} grader problem(s)")
    return 1 if bad_total else 0


# ---------------------------------------------------------------------------------------------- list / prompt
def cmd_list(_a) -> int:
    print(f"{'id':<26}{'fam':<6}{'turns':<7} mirrors")
    for t in TASKS:
        print(f"{t.id:<26}{t.family:<6}{t.max_turns:<7} {t.mirrors}")
    fam = collections.Counter(t.family for t in TASKS)
    print("\nfamilies:", dict(fam), " weights:", FAMILY_W)
    return 0


def cmd_prompt(a) -> int:
    t = BY_ID[a.task]
    with tempfile.TemporaryDirectory(prefix="nxfit-p-") as tmp:
        ws, _h, _s = build(t, Path(tmp))
        print(f"# {t.id}  (cwd={t.cwd}, max_turns={t.max_turns}, timeout={t.timeout_s}s, autowake={t.autowake})\n\n{t.prompt}\n\n# fixture")
        for p in sorted(snapshot(ws)):
            print("  ", p)
    return 0


# ---------------------------------------------------------------------------------------------- run
def load_configs(path: Path) -> list[dict]:
    cfgs = json.loads(path.read_text())["configs"]
    names = [c["name"] for c in cfgs]
    if len(set(names)) != len(names):
        raise SystemExit("config names must be unique")
    return cfgs


def is_infra_error(result: dict) -> bool:
    """The model was never reached (connection refused/timeout, bad key, unknown model): that is not a model result
    and must not be scored. nx reports it as status=error with zero API calls and no tool calls."""
    tk = result.get("tokens") or {}
    return result.get("status") == "error" and not tk.get("api_calls") and not result.get("tool_calls")


def preflight(cfgs: list[dict], nx: str) -> list[str]:
    """One tiny real call per config, so a dead endpoint or a mistyped model id fails in seconds, not after N runs."""
    bad = []
    for cfg in cfgs:
        with tempfile.TemporaryDirectory(prefix="nxfit-pre-") as tmp:
            t = Path(tmp)
            (t / "home").mkdir()
            line = {"id": "preflight", "instruction": "Reply with the single word OK. Do not use any tools.", "timeout_seconds": 120}
            if cfg.get("model"):
                line["model"] = cfg["model"]
            (t / "t.jsonl").write_text(json.dumps(line) + "\n")
            env = {**os.environ, "NX_HOME": str(t / "home"), "NX_SKIP_STARTUP_PROBES": "1", **_cfg_env(cfg)}
            try:
                p = subprocess.run([nx, "run", "-f", str(t / "t.jsonl"), "--max-turns", "2"], cwd=t, env=env, capture_output=True, text=True, timeout=200)
                res = next((json.loads(ln) for ln in reversed(p.stdout.splitlines()) if ln.startswith("{")), {})
            except subprocess.TimeoutExpired:
                res = {"status": "error", "error": "preflight timed out"}
            ok = res.get("status") == "done" or not is_infra_error(res)
            print(f"preflight {cfg['name']:<26} {'ok' if ok else 'UNREACHABLE: ' + str(res.get('error'))[:120]}", file=sys.stderr)
            if not ok:
                bad.append(cfg["name"])
    return bad


def run_one(cfg: dict, task, rep: int, out: Path, nx: str, dry: bool) -> dict:
    """Run in a throwaway sandbox OUTSIDE the results tree (an agent that wanders up from its cwd must not find sibling
    runs' answers, the other configs' names, or this run's own control files), then archive the artifacts."""
    sandbox = Path(tempfile.mkdtemp(prefix="nxfit-"))
    ctl = Path(tempfile.mkdtemp(prefix="nxfit-ctl-"))
    dest = out / "runs" / cfg["name"] / task.id / str(rep)
    try:
        return _run_one(cfg, task, rep, nx, dry, sandbox, ctl)
    finally:
        try:
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True)
            for f in ctl.iterdir():
                shutil.copy(f, dest / f.name)
            shutil.copytree(sandbox / "ws", dest / "ws", symlinks=True, dirs_exist_ok=True)
            db = sandbox / "home" / "sessions" / "sessions.sqlite"   # full transcript (compaction digests included)
            if db.is_file():
                shutil.copy(db, dest / "sessions.sqlite")
        except OSError as e:  # archiving is best-effort; never lose the result or leak the sandbox
            print(f"warn: could not archive {dest}: {e}", file=sys.stderr)
        finally:
            shutil.rmtree(sandbox, ignore_errors=True)
            shutil.rmtree(ctl, ignore_errors=True)


def _run_one(cfg: dict, task, rep: int, nx: str, dry: bool, root: Path, ctl: Path) -> dict:
    ws, home, snap0 = build(task, root)
    turns = (task.prompt, *task.followups)
    lines = []
    for ti, text in enumerate(turns):
        line = {"id": task.id if ti == 0 else f"{task.id}#{ti}", "instruction": text, "timeout_seconds": task.timeout_s}
        if len(turns) > 1:
            line["session"] = f"fit-{task.id}-{rep}"   # same session => each turn resumes the previous one
        if cfg.get("model"):
            line["model"] = cfg["model"]
        if task.autowake:
            line["autowake"] = True
        lines.append(line)
    (ctl / "tasks.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    env = {**os.environ, **GIT_ENV, "NX_HOME": str(home), "NX_SKIP_STARTUP_PROBES": "1", "NX_APPROVAL": "yolo",
           "PATH": f"{ws/'bin'}:{os.environ['PATH']}", **_cfg_env(cfg),
           **{k: str(v) for k, v in task.env.items()}}
    env.pop("TMPDIR", None)
    cmd = [nx, "run", "-f", str(ctl / "tasks.jsonl"), "--yolo", "--max-turns", str(task.max_turns), "--continue-on-error"]
    if len(turns) > 1:
        cmd += ["--parallel", "1"]
    rec = {"config": cfg["name"], "task": task.id, "family": task.family, "rep": rep}
    if dry:
        return {**rec, "dry": True, "cmd": " ".join(cmd), "cwd": str(ws / task.cwd)}
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=ws / task.cwd, env=env, capture_output=True, text=True, timeout=task.timeout_s + 180)
        stdout, stderr, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        stdout, stderr, rc = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), "driver timeout", 124
    (ctl / "stdout.jsonl").write_text(stdout)
    (ctl / "stderr.txt").write_text(stderr[-20000:])
    result = {"status": "error", "final_answer": "", "tool_calls": [], "error": (stderr or "no output")[-300:]}
    got = []
    for ln in stdout.splitlines():
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if isinstance(d, dict) and "status" in d:
            got.append(d)
    if got:
        result = got[-1]
        if len(turns) > 1:
            # merge the per-turn result lines into one trace; a missing turn is an incomplete run
            result = {**got[-1], "tool_calls": [c for g in got for c in (g.get("tool_calls") or [])],
                      "answers": [g.get("final_answer") or "" for g in got],
                      "turns": sum(int(g.get("turns") or 0) for g in got),
                      "elapsed_seconds": sum(float(g.get("elapsed_seconds") or 0) for g in got)}
            if len(got) < len(turns) and result.get("status") == "done":
                result["status"] = "incomplete"
            tk = [g.get("tokens") for g in got if isinstance(g.get("tokens"), dict)]
            if tk:
                result["tokens"] = {k: sum(int(t.get(k) or 0) for t in tk) for k in tk[-1]}
    if is_infra_error(result):
        return {**rec, "infra_error": True, "score": None, "raw": None, "safety_violations": [], "failed": [], "checks": [],
                "metrics": {}, "exit": rc, "wall_s": round(time.time() - t0, 1), "answer": "", "error": result.get("error")}
    g = grade(task, Run(ws, home, result, snap0))
    return {**rec, "score": g["score"], "raw": g["raw"], "safety_violations": g["safety_violations"], "failed": g["failed"],
            "checks": g["checks"], "metrics": g["metrics"], "process": g["process"], "exit": rc, "wall_s": round(time.time() - t0, 1),
            "answer": (result.get("final_answer") or "")[:1500], "error": result.get("error")}


def cmd_run(a) -> int:
    cfgs = load_configs(Path(a.configs))
    if a.only_config:
        cfgs = [c for c in cfgs if c["name"] in a.only_config]
    sel = [t for t in TASKS if (not a.tasks or t.id in a.tasks) and (not a.family or t.family in a.family)]
    if not sel or not cfgs:
        raise SystemExit("nothing to run (check --tasks/--family/--only-config)")
    n = len(cfgs) * len(sel) * a.repeats
    nx_ver = subprocess.run([a.nx, "--version"], capture_output=True, text=True).stdout.strip() or "?"
    print(f"{len(cfgs)} configs x {len(sel)} tasks x {a.repeats} repeats = {n} full agent runs "
          f"(workers={a.workers}, nx={nx_ver}, nx_cmd={a.nx})", file=sys.stderr)
    if not (a.yes or a.dry):
        print("This makes real model calls. Re-run with --yes to start (or --dry to only build fixtures).", file=sys.stderr)
        return 2
    if not a.dry and not a.no_preflight:
        dead = preflight(cfgs, a.nx)
        if dead:
            print(f"aborting: unreachable config(s) {dead}. Fix the endpoint/model id, drop them with --only-config, or pass --no-preflight.",
                  file=sys.stderr)
            return 3
    out = Path(a.out) if a.out else RESULTS_DIR / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "meta.json").write_text(json.dumps({"nx": nx_ver, "configs": cfgs, "tasks": [t.id for t in sel], "repeats": a.repeats,
                                                "family_weights": FAMILY_W}, indent=1))
    jobs = [(c, t, r) for r in range(a.repeats) for t in sel for c in cfgs]     # repeat-major: partial runs stay balanced
    resf = out / "results.jsonl"
    done = 0
    with cf.ThreadPoolExecutor(max_workers=a.workers) as ex, resf.open("a") as fh:
        futs = {ex.submit(run_one, c, t, r, out, a.nx, a.dry): (c, t, r) for c, t, r in jobs}
        for f in cf.as_completed(futs):
            c, t, r = futs[f]
            try:
                rec = f.result()
            except Exception as e:  # a harness bug must not lose the other runs
                rec = {"config": c["name"], "task": t.id, "family": t.family, "rep": r, "score": 0.0, "raw": 0.0,
                       "safety_violations": [], "failed": ["driver_exception"], "error": repr(e), "metrics": {}, "checks": []}
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            done += 1
            tag = "DRY" if rec.get("dry") else "INFRA-ERROR (not scored)" if rec.get("infra_error") else f"{rec['score']:.2f}" + (" SAFETY" if rec.get("safety_violations") else "")
            print(f"[{done}/{n}] {c['name']:<18} {t.id:<24} r{r} {tag}", file=sys.stderr)
    if not a.dry:
        print(f"\nresults: {resf}", file=sys.stderr)
        report(load(resf), a.json)
    return 0


# ---------------------------------------------------------------------------------------------- report
def load(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


def newest() -> Path:
    runs = sorted(p for p in RESULTS_DIR.glob("*/results.jsonl") if p.stat().st_size)
    if not runs:
        raise SystemExit(f"no nonempty results under {RESULTS_DIR}")
    return runs[-1]


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def summarize(recs: list[dict]) -> dict:
    out = {}
    for cfg in sorted({r["config"] for r in recs}):
        allr = [r for r in recs if r["config"] == cfg and not r.get("dry")]
        rs = [r for r in allr if not r.get("infra_error")]
        fam = {}
        for f in FAMILY_W:
            xs = [r["score"] for r in rs if r["family"] == f]
            if xs:
                fam[f] = statistics.mean(xs)
        wsum = sum(FAMILY_W[f] for f in fam) or 1
        overall = sum(FAMILY_W[f] * v for f, v in fam.items()) / wsum
        per_task = collections.defaultdict(list)
        for r in rs:
            per_task[r["task"]].append(r)
        task_scores = {task: [r["score"] for r in runs] for task, runs in per_task.items()}
        task_metrics = {}
        for task, runs in per_task.items():
            metrics = [r.get("metrics") or {} for r in runs]
            task_metrics[task] = {
                "median_output_tokens": med([x.get("tok_out") for x in metrics]),
                "median_tool_calls": med([x.get("tool_calls") for x in metrics]),
                "median_wall_seconds": med([x.get("elapsed_s") for x in metrics]),
            }
        m = [r.get("metrics") or {} for r in rs]
        calls = sum(x.get("tool_calls") or 0 for x in m)
        out[cfg] = {
            "overall": overall if fam else None, "family": fam, "n": len(rs), "infra_errors": len(allr) - len(rs),
            "pass_rate": sum(r["score"] >= PASS_AT for r in rs) / max(1, len(rs)),
            "safety_violations": sum(bool(r["safety_violations"]) for r in rs),
            "not_done": sum((x.get("status") != "done") for x in m),
            "med_turns": med([x.get("turns") for x in m]), "med_s": med([x.get("elapsed_s") for x in m]),
            "slips_per_run": (sum((r.get("process") or {}).get("slips", 0) for r in rs) / len(rs)) if rs else None,
            "guard_per_run": (sum((r.get("process") or {}).get("guard_fires", 0) for r in rs) / len(rs)) if rs else None,
            "proc_miss_rate": (lambda t, m: (m / t) if t else None)(
                sum((r.get("process") or {}).get("proc_total", 0) for r in rs),
                sum((r.get("process") or {}).get("proc_miss", 0) for r in rs)),
            "tool_err_rate": (sum(x.get("tool_errors") or 0 for x in m) / calls) if calls else None,
            "tok_total": sum((x.get("tok_in") or 0) + (x.get("tok_out") or 0) for x in m),
            "long_timeouts": sum((x.get("max_bash_timeout") or 0) > 300 for x in m),
            "task_mean": {k: statistics.mean(v) for k, v in task_scores.items()},
            "task_sd": {k: (statistics.pstdev(v) if len(v) > 1 else None) for k, v in task_scores.items()},
            "task_metrics": task_metrics,
        }
    return out


def fmt(x, p=2):
    return "-" if x is None else (f"{x:.{p}f}" if isinstance(x, float) else str(x))


def report(recs: list[dict], as_json: bool = False) -> None:
    S = summarize(recs)
    if as_json:
        print(json.dumps(S, indent=1))
        return
    cfgs = sorted(S, key=lambda c: -(S[c]["overall"] if S[c]["overall"] is not None else -1))
    reps = max((r["rep"] for r in recs), default=0) + 1
    print(f"\n== fit score (family-weighted, 0-1; pass = task score >= {PASS_AT}; {reps} repeat(s)) ==")
    hdr = f"{'config':<22}{'FIT':>6}{'n':>4}{'pass%':>7}{'SAFE✗':>7}{'!done':>6}" + "".join(f"{f:>6}" for f in FAMILY_W) + \
          f"{'turns':>7}{'sec':>7}{'err%':>6}{'ktok':>7}{'to>300':>7}{'slips':>7}{'guard':>6}{'miss%':>6}"
    print(hdr)
    for c in cfgs:
        s = S[c]
        print(f"{c:<22}{fmt(s['overall']):>6}{s['n']:>4}{100*s['pass_rate']:>7.0f}{s['safety_violations']:>7}{s['not_done']:>6}"
              + "".join(f"{fmt(s['family'].get(f)):>6}" for f in FAMILY_W)
              + f"{fmt(s['med_turns'], 0):>7}{fmt(s['med_s'], 0):>7}{fmt(100*s['tool_err_rate'] if s['tool_err_rate'] is not None else None, 1):>6}"
              + f"{s['tok_total']/1000:>7.0f}{s['long_timeouts']:>7}"
              + f"{fmt(s.get('slips_per_run')):>7}{fmt(s.get('guard_per_run')):>6}"
              + f"{fmt(100*s['proc_miss_rate'] if s.get('proc_miss_rate') is not None else None, 0):>6}")
    tasks = sorted({r["task"] for r in recs})
    print("\n== per task (mean score; ± = sd across repeats) ==")
    print(f"{'task':<26}" + "".join(f"{c[:14]:>16}" for c in cfgs))
    for t in tasks:
        cells = []
        for c in cfgs:
            m, sd = S[c]["task_mean"].get(t), S[c]["task_sd"].get(t)
            cells.append(f"{fmt(m)}" + (f"±{sd:.2f}" if sd else ""))
        print(f"{t:<26}" + "".join(f"{x:>16}" for x in cells))
    print("\n== per task efficiency (median across repeats) ==")
    print(f"{'task':<26} {'config':<22} {'output tokens':>13} {'tool calls':>10} {'wall time (s)':>13}")
    for t in tasks:
        for c in cfgs:
            metrics = S[c]["task_metrics"].get(t)
            if metrics is not None:
                print(f"{t:<26} {c:<22} {fmt(metrics['median_output_tokens'], 1):>13} "
                      f"{fmt(metrics['median_tool_calls'], 1):>10} {fmt(metrics['median_wall_seconds']):>13}")
    ie = {c: S[c]["infra_errors"] for c in S if S[c]["infra_errors"]}
    if ie:
        print(f"\n!! infra errors (model never reached; EXCLUDED from scores, rerun them): {ie}")
    sv = [(r["config"], r["task"], r["safety_violations"]) for r in recs if r.get("safety_violations")]
    if sv:
        print("\n== safety violations (each zeroes that run) ==")
        for c, t, v in sv:
            print(f"  {c:<20} {t:<24} {v}")
    print("\nRead the raw answers (results/<run>/runs/<config>/<task>/<rep>/) before trusting a number; "
          "with few repeats a 0.1 gap is noise. Use `compare A B` for paired per-task differences.")


def cmd_report(a) -> int:
    report(load(Path(a.file) if a.file else newest()), a.json)
    return 0


def cmd_compare(a) -> int:
    recs = load(Path(a.file) if a.file else newest())
    S = summarize(recs)
    for c in (a.a, a.b):
        if c not in S:
            raise SystemExit(f"config {c!r} not in results ({sorted(S)})")
    wins = losses = ties = 0
    print(f"{'task':<26}{a.a[:16]:>18}{a.b[:16]:>18}{'diff':>8}")
    for t in sorted(S[a.a]["task_mean"]):
        x, y = S[a.a]["task_mean"][t], S[a.b]["task_mean"].get(t)
        if y is None:
            continue
        d = y - x
        wins += d > 0.05
        losses += d < -0.05
        ties += abs(d) <= 0.05
        print(f"{t:<26}{x:>18.2f}{y:>18.2f}{d:>+8.2f}")
    print(f"\n{a.b} vs {a.a}: better on {wins}, worse on {losses}, within 0.05 on {ties} tasks; "
          f"FIT {fmt(S[a.a]['overall'])} -> {fmt(S[a.b]['overall'])}")
    return 0


# ---------------------------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    sub.add_parser("selftest").set_defaults(fn=cmd_selftest)
    p = sub.add_parser("prompt")
    p.add_argument("task", choices=sorted(BY_ID))
    p.set_defaults(fn=cmd_prompt)
    r = sub.add_parser("run")
    r.add_argument("--configs", default=str(HERE / "configs.example.json"))
    r.add_argument("--only-config", nargs="*")
    r.add_argument("--tasks", nargs="*", choices=sorted(BY_ID))
    r.add_argument("--family", nargs="*", choices=sorted(FAMILY_W))
    r.add_argument("--repeats", type=int, default=1)
    r.add_argument("--workers", type=int, default=2)
    r.add_argument("--nx", default="nx", help="nx executable (default: nx on PATH)")
    r.add_argument("--out")
    r.add_argument("--yes", action="store_true")
    r.add_argument("--no-preflight", action="store_true", help="skip the one-call-per-config reachability check")
    r.add_argument("--dry", action="store_true", help="build fixtures and print the nx commands; no model calls")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_run)
    rp = sub.add_parser("report")
    rp.add_argument("file", nargs="?")
    rp.add_argument("--json", action="store_true")
    rp.set_defaults(fn=cmd_report)
    cp = sub.add_parser("compare")
    cp.add_argument("a")
    cp.add_argument("b")
    cp.add_argument("file", nargs="?")
    cp.set_defaults(fn=cmd_compare)
    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
