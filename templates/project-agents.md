# Project Agent Instructions

## Run state and workflow

- **Run state** lives in `.opencode/state.json` (plus append-only `.opencode/history.jsonl`), managed exclusively by the orchestrator via `python3 ~/.config/opencode/scripts/orch.py`. Do **not** create or maintain `HANDOFF.md`.
- **Architecture & specs** live in `.opencode/plan.md` (static after approval except on explicit replans) and per-story files under `.opencode/stories/<ID>.md`.
- **Subagents** (implementers and reviewers) do not edit `.opencode/state.json`, `.opencode/plan.md`, or `AGENTS.md` unless explicitly assigned. Implement only the assigned story; `COMPLETE` means awaiting independent quality review, not whole-project delivery.
- **Git hygiene:** When this repository uses git, the orchestrator commits once per quality-approved (`PASS`) story so `git log` and `git diff` remain ground truth for completed and in-progress work. Never commit unverified work or push unless asked.
- **Durable knowledge:** Keep standing project rules, commands, and constraints in `AGENTS.md`. Capture non-obvious reusable recipes in `.opencode/skills/<kebab-name>/SKILL.md`. Never store secrets in repo or `.opencode/` files.

## Visual evidence

Read image files directly with `read` for screenshots, images, diagrams, or rendered UI. If `read` fails or the session model does not accept image input, say so and name the exact paths. Do not guess unseen pixels or infer details that are not visible.

## Project-specific guidance

Add the established stack, setup/test commands, architecture references, and constraints here as they become known. Do not invent commands or copy unrelated project conventions.
