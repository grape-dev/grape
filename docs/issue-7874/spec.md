# Issue #7874 — Skill entry (SKILL.md) empty: detect, re-pull, and notice with skill_id

## Problem
A materialized skill directory ended up with a 0-byte `SKILL.md` while
`references/` had content. Materialization reported success and the
`[Skill Materialization Notice]` did not carry the bound `skill_id`, so the
agent had to search the skill registry by name before fetching it by id.

## Scope
- Treat an entry document as usable only when it exists and its stripped
  content is non-empty (same predicate across worker/direct paths).
- Re-pull the bound skill from its registered source when the entry is empty;
  mark `recovered` on success, otherwise keep the degraded reason and emit
  the unavailable notice / `FALLBACK.md`.
- Include the bound `skill_id` in `[Skill Materialization Notice]` and the
  `grape skills detail --skill_id <id> --json-out` command.

## Out of scope
- Skill package authoring, the download 404 issue, and manifest mismatch work.
