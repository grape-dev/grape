# Issue #7874 — Implementation plan

1. `src/domains/runtime/engine/skill_materialize.py`
   - add `skill_entry_readable` / `skill_entry_text_readable` /
     `skill_detail_hint` helpers and structured entry issue codes;
   - use the readable-entry predicate in consistency checks, scan helpers and
     re-pull post-checks; treat an existing-but-empty `SKILL.md` as a failing
     consistency result so the gate attempts self-heal / registry re-pull;
   - make `write_skill_fallback` guard on a readable entry, not file existence;
   - propagate the bound `skill_id` through a degraded result.

2. `src/domains/runtime/agents/materializer/skill.py`
   - verify the entry after OBS upload and after inline writes via sink
     read-back using the shared readable predicate; unavailable or empty
     read-back fails closed;
   - attempt a re-pull on an empty entry through `repull_registered_skill`
     (registry source, not only the same OBS URL), then verify again; mark
     `recovered` on success and degrade with `FALLBACK.md` + notice on failure;
   - include the bound `skill_id` in the degrade notice.

3. `src/domains/runtime/pipeline/event_pipeline.py` and
   `src/domains/runtime/engine/agent.py`
   - pass the bound skill id into materialization; emit the real `skill_id`
     command in direct and worker notices; route the worker re-pull branch on
     the structured unreadable-entry code (not reason substrings) and pass the
     caller stage into the re-pull trail; reject empty entries in prompt path
     resolution.

4. Add `tests/runtime/test_issue_7874_skill_empty_entry.py` covering 0-byte
   entries with normal references for cloud, direct, worker and
   consistency-gate paths, and register it in `.github/workflows/lint.yml`.
