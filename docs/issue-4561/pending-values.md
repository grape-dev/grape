# Issue #4561 — Numeric value sources (B2)

All numeric constants introduced for the git-repo compare endpoint are
source-backed. No provisional `<undecided: ...>` numeric default remains.
Changing a value requires updating this ledger and the adjacent code comment
in the same commit.

## Source-backed values

| Setting | Default | Location | Env override | Source | Rationale |
|---|---:|---|---|---|---|
| `_COMPARE_DETAIL_MAX_WORKERS` | 8 | `src/domains/runtime/vcs/git_repo_support.py` | `GRAPE_COMPARE_DETAIL_MAX_WORKERS` | Repository precedent (five-source ① existing project record): `docs/issue-7793/pending-values.md` records the rationale for I/O concurrency default 8, matching `GRAPE_LEDGER_MAX_WORKERS` (`src/domains/runtime/engine/repogit.py`), `src/domains/mgmt/routes/repos.py`, `src/domains/runtime/engine/local_probe.py`, and `_ATTACH_LIST_CONCURRENCY` (`src/domains/runtime/routes/issues.py`). | Bounded upstream reads per compare page aligned with existing repository concurrency default; env override allows deployment tuning. |
| `_COMPARE_COMMITS_UPSTREAM_CAP` | 250 | `src/domains/runtime/vcs/git_repo_support.py` | none | Vendor API docs (five-source ②): GitHub REST "Compare two commits" states that calling without `page`/`per_page` limits the returned list to 250 commits — https://docs.github.com/en/rest/commits/commits#compare-two-commits | Provider compare is called without pagination; 250 is the documented upstream bound and conservative truncation signal across providers. |
| `_DEFAULT_COMMIT_FILES_UPSTREAM_CAP` | 300 | `src/domains/runtime/vcs/git_repo_support.py` | none | Vendor API docs (five-source ②): GitHub REST "Get a commit" / "Compare two commits" default JSON file listing is limited to 300 files per response (Link pagination up to 3000 for Get a commit; compare lists up to 300 changed files) — https://docs.github.com/en/rest/commits/commits#get-a-commit | Conservative fallback for providers that do not declare a documented per-commit cap (GitCode 100, GitHub 300). |
| `COMMIT_FILES_UPSTREAM_CAP` (gitcode) | 100 | `src/domains/runtime/vcs/providers/gitcode.py` | none | Vendor API docs (five-source ②): GitCode `GET /api/v5/repos/{owner}/{repo}/commits/{sha}` `show_diff=true` returns a `files` field containing at most 100 changed file names — https://docs.gitcode.com/docs/apis/get-api-v-5-repos-owner-repo-commits-sha (local copy: `docs/new-version/gitcode-api-guidance.md`) | Documented GitCode per-commit file cap. |
| `COMMIT_FILES_UPSTREAM_CAP` (github) | 300 | `src/domains/runtime/vcs/providers/github.py` | none | Vendor API docs (five-source ②): GitHub REST "Get a commit" default JSON response returns the first 300 files (Link pagination covers remaining files up to 3000) — https://docs.github.com/en/rest/commits/commits#get-a-commit | Documented GitHub per-response/per-commit file cap. |