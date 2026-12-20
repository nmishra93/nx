# Repository Guidelines

## Handoffs
<!-- handoffs-standard -->
Workstream state (decisions, what is measured, what is still running, next steps) lives in `handoffs/HANDOFF_<slug>.md` with YAML frontmatter, not in this file. Before starting work run `uv run ../tools/handoffs.py list --project nx` (or `ls ../handoffs/HANDOFF_*.md`) and read any `active` or `blocked` handoff first, in its `read_first` order; start one with `uv run ../tools/handoffs.py brief <slug>` then `claim <slug>`; before you stop refresh its `## Start here`, `next` and `needs_human` and run `close-out <slug>` (do not hand-edit `repos`/`touched`/`claimed_by`). Standard: `../AGENTS/handoffs.md`.

## Workspace invariants (override this file)

This is one project inside the `~/Documents/Projects` workspace. Its safety invariants — protected paths (shared `lake/data/**`, prediction archives, `_superseded/_scratch/_misc`), the compute lock, git isolation, and the autonomy line (**permission to edit code is never permission to run an experiment**) — live in [`../AGENTS/boundaries.md`](../AGENTS/boundaries.md) and override this file; project docs may tighten, never relax them.

## Commands

```bash
uv pip install -e .                 # install the CLI and runtime dependencies
uv run pytest tests/ -n 8           # run pytest-style tests in parallel (eight workers maximum)
uv run python3 tests/test_sources.py # run a standalone assertion-style test
uv run ruff check .                 # lint gate — must be clean before committing
uv run ty check nx                  # type check; no new diagnostics in touched files
nx --help                           # inspect the installed CLI
```

Full-suite-run troubleshooting, flake handling, and testing guidelines: `docs/agents-testing.md`. Run only one full suite on a host at a time.

## Quick rules contributors break

- The main `SYSTEM` prompt is a module constant in `nx/__init__.py` (load-bearing on the token floor; its bytes are pinned by `_prefix.py`). Satellite system prompts live in `nx/_prompts.py` — edit prompts there, in one file, and the consuming module picks the constant up.
- Semver: bump version numbers as changes are made.
- Clean-tree policy: after every change `git status` must be fully clean; land scoped commits, commit or delete scratch files, gitignore generated artifacts.
- Every change to `nx/` or `tests/` passes `uv run ruff check .` (hard gate) and adds no new `uv run ty check nx` diagnostics in touched files.
- Name tests `test_*.py`/`test_*`; add a focused regression test for parsing, approval, terminal, or concurrency changes; run the full suite for behavioral changes.
- Prefer a new focused `nx/_feature.py` module over growing `__init__.py`; standard Python style (`snake_case`, `CapWords`, `NX_*` env names).
- Adding an always-on tool? Consider tier-2 gating in `nx/_tool_gates.py` first — the prompt/schema budget (~5K token floor) is enforced mechanically. See `docs/agents-conventions.md`.
- Config via `NX_*` env vars, not config-file formats; new slash commands, tools, prompts, and env vars have required touch points (see `CONTRIBUTING.md`).

## Where the detail lives

- `docs/agents-architecture.md` — full module map / project structure & organization.
- `docs/agents-testing.md` — test commands in depth, full-suite failure checklist, flake policy, xdist/isolation rules, lint & type-check policy.
- `docs/agents-conventions.md` — coding style, prompt & schema budget, ruff config notes, semver & clean-tree policies, commit/PR guidelines, project tools, configuration & documentation rules.
- `docs/README`-adjacent references: `README.md` (user reference), `CONTRIBUTING.md` (required touch points), `docs/REFERENCE.md`, `docs/ROADMAP.md`.
