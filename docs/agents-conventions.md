# nx — Conventions, Policies & Configuration (moved verbatim from AGENTS.md)

## Semver Policy

From now on we follow semver; bump version numbers as changes are made.

## Clean-Tree Policy

After every feature, bugfix, or doc update, `git status` must be fully clean —
nothing modified, staged, or untracked. Land scoped commits per logical unit;
audit scratch/notes files, then commit or delete them; gitignore generated
artifacts (benchmarks, build outputs).

## Coding Style & Naming Conventions

Use standard Python conventions: four-space indentation, `snake_case` functions and variables, `CapWords` classes, and descriptive `NX_*` names for environment settings. Prefer a new focused `nx/_feature.py` module over growing `__init__.py`.

### Prompt & schema budget

We target models with 128K-1M-token context windows, so the per-turn floor of `SYSTEM` prompt + always-on tool schemas is held under a **hard, recorded budget of ~5K tokens** (`BUDGET_TOKENS` in `tests/test_initial_context.py`; currently 6000, measured floor ~5.5K (5547) per the 0.171.5 measurement; `SOFT_TOKENS = BUDGET_TOKENS - 50`). Within that ceiling, favor *clarity over terseness*: every argument the model can pass gets a `description`, overlapping tools name each other, and self-healing behavior is spelled out in the schema. Do not abbreviate prose to save a handful of tokens — the budget is enforced mechanically, so a schema only needs trimming when the floor actually approaches the ceiling.

The budget is a forcing function, not a soft warn: a change that pushes the floor past `BUDGET_TOKENS` fails the suite until either a schema is trimmed or the number is raised **with a ledger entry justifying the cost**. A new always-on tool should first consider displacing an existing one into tier 2 (a `_TOOL_GATES` entry in `nx/_tool_gates.py`, surfaced by `search_tools`) — tier-2 tools cost 0 tokens until used. Adding a gated tool is a **one-file** change: one entry in `_TOOL_GATES` plus one in `_GATE_REFUSALS`, both in `nx/_tool_gates.py` — the gate vector, the withheld-tool refusals, and run_tool's pre-dispatch re-check all derive from that registry. See CONTRIBUTING.md for the tool touch points.

Prompt changes: the satellite system prompts (risk classifier, evidence reducer, session descriptions, sub-agent read/write/implementer scopes) live in `nx/_prompts.py` — edit them there, in one file, and the consuming module picks the constant up. Only the main `SYSTEM` lives in `nx/__init__.py`. `tests/perf/baselines.json`'s `conftest_snapshot` ledger pins the module-count cost of the conftest state rewind: splitting a module means re-recording it (and a large split means raising the budget with a justification, as was done for the 0.89.0 decomposition).

Ruff configuration includes two intentional `per-file-ignores` blocks in `pyproject.toml` — `nx/__init__.py` (F401, E402) and `tests/**` (E402, E702, E731, E741, F841) — plus an explicit `[tool.ruff.lint] select = ["E4", "E7", "E9", "F"]` (ruff 0.16+ otherwise defaults to all rules); preserve these rather than rearranging imports solely for linting.

## Commit & Pull Request Guidelines

Recent commits use short imperative subjects, commonly `fix: ...` for corrections (for example, `fix: preserve dropped tool tail during compression`). Keep commits narrowly scoped. Pull requests should explain the user-visible change, testing performed, and any configuration/documentation impact; link related issues when available. Include terminal screenshots only for UI or rendering changes.

## Project Tools

`.nx/tools/docupathic.py` wraps the `docupathic` research-corpus CLI (BM25 search, get, describe, status). When `NX_PROJECT_TOOLS=1`, discover the exact schemas with `search_project_tools` before first use, then invoke them via `call_project_tool` — do not ask the user to run these, and prefer them over re-deriving searches with `run_bash`. Structured queries (counts, filters, joins) go through the built-in `duckdb` tool against `<root>/docupathic.duckdb`.

## Configuration & Documentation

Use environment variables rather than adding a config-file format. Give new tunables an `NX_*` name, a safe default, and a README entry. New slash commands must be implemented in the appropriate `_repl*`/`_sessions_cmd` module (`nx/_repl.py`, `nx/_repl_settings_cmds.py`, `nx/_sessions_cmd.py`), registered in `_REPL_COMMANDS`, added to `_chatbox.py` completion data, and documented in the README.
