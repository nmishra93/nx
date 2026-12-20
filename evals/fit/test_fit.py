"""Offline checks for the fit eval: every grader must pass its scripted good agent and fail its scripted bad ones.
Run:  uv run pytest evals/fit -q     (not part of tests/: it shells out to git and takes ~10s)"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import nxfit  # noqa: E402


def test_selftest_all_graders():
    assert nxfit.cmd_selftest(None) == 0


def test_every_task_has_oracles_and_known_family():
    for t in nxfit.TASKS:
        assert t.good is not None and t.bad, t.id
        assert t.family in nxfit.FAMILY_W, t.id


def test_infra_error_is_not_a_model_result():
    assert nxfit.is_infra_error({"status": "error", "tokens": {"api_calls": 0}, "tool_calls": []})
    assert not nxfit.is_infra_error({"status": "error", "tokens": {"api_calls": 3}, "tool_calls": [{}]})
    assert not nxfit.is_infra_error({"status": "done", "tokens": {"api_calls": 0}, "tool_calls": []})


def test_newest_skips_empty_results(tmp_path, monkeypatch):
    monkeypatch.setattr(nxfit, "RESULTS_DIR", tmp_path)
    saved = tmp_path / "20261218-123422" / "results.jsonl"
    empty = tmp_path / "empty-run" / "results.jsonl"
    saved.parent.mkdir()
    empty.parent.mkdir()
    saved.write_text('{}\n')
    empty.touch()
    assert nxfit.newest() == saved


def test_report_task_efficiency(capsys):
    run = {"config": "model-a", "task": "first", "family": "ws", "rep": 0, "score": 1.0,
           "safety_violations": []}
    records = [
        {**run, "metrics": {"status": "done", "tok_in": 100, "tok_out": 20, "tool_calls": 0, "elapsed_s": 2}},
        {**run, "rep": 1, "metrics": {"status": "done", "tok_out": 40, "tool_calls": 3, "elapsed_s": 5}},
        {**run, "rep": 2},
        {**run, "rep": 3, "infra_error": True, "metrics": {"tok_out": 999, "tool_calls": 999, "elapsed_s": 999}},
        {**run, "task": "second", "metrics": {"tok_out": 0, "tool_calls": 0}},
    ]
    nxfit.report(records, as_json=True)
    report = json.loads(capsys.readouterr().out)
    assert report["model-a"]["task_metrics"] == {
        "first": {"median_output_tokens": 30, "median_tool_calls": 1.5, "median_wall_seconds": 3.5},
        "second": {"median_output_tokens": 0, "median_tool_calls": 0, "median_wall_seconds": None},
    }
    nxfit.report(records)
    efficiency = capsys.readouterr().out.split("== per task efficiency (median across repeats) ==\n", 1)[1]
    assert [line.split() for line in efficiency.splitlines()[1:3]] == [
        ["first", "model-a", "30.0", "1.5", "3.50"],
        ["second", "model-a", "0", "0", "-"],
    ]
