# Issue #7874 — Task breakdown

- [x] Unified empty-entry predicate (`skill_entry_readable` / `skill_md_readable`)
      applied to consistency gate, scan, wait and re-pull checks.
- [x] Cloud skill materializer verifies entry after OBS upload / inline write
      via the shared predicate, re-pulls through `repull_registered_skill`,
      marks `recovered` or degrades with `FALLBACK.md` + notice.
- [x] Worker materializer routes re-pull on the structured unreadable-entry
      code, carries `skill_id` in failure notices and writes `FALLBACK.md`.
- [x] Direct materialization passes bound `skill_id` and notice emits
      `grape skills detail --skill_id <id> --json-out`.
- [x] Regression tests: 0-byte entry + normal references (degraded / recovered
      / gate re-pull / direct and worker notice / FALLBACK) registered in CI.
- [x] Inline pre-write integrity check classifies empty/whitespace `SKILL.md`
      payloads via `classify_skill_entry` (same fact as the on-disk unreadable
      entry) and routes them through re-pull / degrade; only a truly missing
      entry or absent references stay fail-closed. Inline empty/whitespace and
      missing-entry regression cases added.
- [x] Empty-entry state tracked per skill name across sources: an inline
      `skill_files` write that reads back a readable `SKILL.md` clears that
      skill from the unresolved set and records `recovered`, so mixed
      OBS-empty + readable-inline payloads succeed instead of degrading.
      Mixed-source regression added.
