# Contributing to Grape

> Grape — AI Native DevOps: turn any Git project into an AI-driven development workflow where people set requirements and review, while agents handle delivery.
> This guide covers collaboration, branching, releases, and quality standards. **Read it before your first PR — it takes about five minutes.**

**English** | [中文](CONTRIBUTING.zh.md)

**Quick navigation**

| What you want to do | Where to look |
|---------------------|---------------|
| Make your first contribution (newcomer) | [Newcomer path](#16-newcomer-path-good-first-issue) |
| Report a bug or propose an idea | [Issues](#3-issues-discuss-first) |
| Start coding | [Branch model](#2-branch-model) → [Contribution workflow](#4-contribution-workflow-from-issue-to-merge) |
| Write a commit message | [Commit message conventions](#5-commit-message-conventions) |
| Run the tests | [Code quality requirements](#7-code-quality-requirements) |
| Release schedule | [Daily builds and release cadence](#9-daily-builds-and-release-cadence) |
| Critical defects | [Critical defect hotfix channel](#10-critical-defect-hotfix-channel) |
| Contribute without code | [Contributing without code](#174-contributing-without-code) |

---

## 1. Workflow at a Glance

```
External PRs ──────────▶ dev   development trunk; humans and agents open PRs here
                          │
                          │ force-pushed daily at 15:00
                          ▼
                        daily   daily build; fixed branch name, versions tracked by tag
                          │                     │
         15:00 deployed to test env     19:00 deployed to production
                          │
                          │ force-pushed daily at 15:00 by grape_bot
                          ▼
                         main   stable branch; sole public release, no PRs accepted
                          │
                          │ synced daily at 15:00; weekly release cut Tuesdays 09:00
                          ▼
                GitHub: main + dev (these two branches only)
```

- **`dev` is the shared development trunk** for humans and agents, and the only branch that accepts pull requests at any time.
- **`daily` is the daily build branch**: the branch name is fixed and each day's version is distinguished by a **tag**, so rolling back means checking out that tag.
- **`main` is the stable branch**: only `grape_bot` force-pushes to it from `daily`, and it does not accept pull requests. It gives external developers the latest verified release.
- On GitHub, only `main` and `dev` are mirrored; `dev` stays open to merges on GitHub.

## 2. Branch Model

### 2.1 Permanent Branches

| Branch | Role | Lifetime | Who can change it | Accepts PRs |
|--------|------|----------|-------------------|-------------|
| `main` | Stable branch: the public release, matching the latest `daily` verified the previous day | Permanent | Force-pushed by `grape_bot` | ❌ No |
| `dev` | Development trunk: day-to-day work by humans and agents | Permanent | Maintainers, contributors, and agents | ✅ Always |
| `daily` | Daily build branch backing the test and production environments | Permanent (fixed name) | Maintainers; force-pushed by `grape_bot` | ⚠️ No, except critical hotfixes |
| `grape_weekly-xx` | Weekly release snapshot (release baseline cut from GitHub `main`) | Weekly | Maintainers | ❌ Read-only snapshot |

### 2.2 Temporary Working Branches

Branches such as `feat/xxx` and `fix/xxx` are **not part of the repository's permanent structure**. They live only for the lifetime of one change: branch from `dev`, open a PR, and delete the branch after merge. They therefore do not appear under permanent branch management, but **every change still has to go through one of them** — direct pushes to `dev`, `daily`, and `main` are not allowed.

| Prefix | Purpose | Branch from | PR target |
|--------|---------|-------------|-----------|
| `feat/` | New features | `dev` | `dev` |
| `fix/` | General bug fixes (do not affect normal use) | `dev` | `dev` |
| `docs/` | Documentation and examples | `dev` | `dev` |
| `refactor/` | Behavior-preserving refactoring | `dev` | `dev` |
| `chore/` | Build, dependencies, and tooling | `dev` | `dev` |
| `hotfix/` | **Critical defects** (blocks development, causes a production outage, or risks data corruption) | **`daily`** | **`daily`**, plus a PR back to `dev` |

- **Naming**: `<prefix>/<issue-number>-<short-description>` in lowercase kebab-case, for example `feat/issue-37-repo-template`.
- **`hotfix/` is the only exception**: it is the only temporary branch based directly on `daily`. After merging into `daily`, you **must** open a PR with the same change to `dev`; otherwise the next day's `dev → daily` force-push will overwrite the fix.
- Delete the remote branch after merge to keep the branch list clean; history stays traceable through PRs and tags.

### 2.3 Core Rules

- **`main` does not accept PRs**: all changes reach `main` through `daily`, which `grape_bot` force-pushes on schedule so external developers always get the previous day's verified version.
- **`dev` is the only PR entry point**: features, documentation, refactoring, and routine bug fixes all branch from `dev` and open a PR back to `dev`.
- **`daily` has a fixed name and uses tags for versions**: for example `daily-2026-12-01`, `daily-2026-12-02`. To roll back, check out the tag directly rather than relying on the branch name to distinguish versions.
- **Fix general bugs in `dev`**: follow the normal PR flow; they reach test and production with the same day's `daily` build.
- **Fix severe bugs in `daily`**: when a defect blocks normal developer use, branch `hotfix/xxx` from `daily`, merge the fix into `daily`, and **open a PR to `dev` with the same fix** so the next `dev → daily` refresh does not overwrite it.
- Branch names use `prefix/short-description` in lowercase kebab-case, for example `feat/issue-37-repo-template`.

### 2.4 Daily Schedule

| Time (Beijing Time, UTC+8) | Action |
|----------------------------|--------|
| Every day 15:00 | Force-push `daily` → `main`; sync `main` to GitHub `main` |
| Every day 15:00 | Sync `dev` to GitHub `dev`; force-reset `daily` from `dev`; deploy `daily` to the test environment and start scenario tests |
| Every day 19:00 | Deploy `daily` to production |
| Every Tuesday 09:00 | Cut `grape_weekly-xx` from GitHub `main`, tag it, and publish Release Notes |

> `grape_bot` runs these jobs on schedule, including public holidays. If production is blocked, maintainers can manually expedite a hotfix (see [§10](#10-critical-defect-hotfix-channel)).

## 3. Issues: Discuss First

**Open an issue and agree on the direction before writing code**, so no work is wasted.

- **Bug reports**: include the runtime environment (OS / Python version), steps to reproduce, expected vs. actual behavior, and relevant logs.
- **Feature requests**: describe the use case, expected behavior, and, optionally, an implementation idea. Where possible, name the Skill / Agent / module involved.
- Suggested issue labels: `bug`, `feature`, `good-first-issue`, `help-wanted`, `p1` (high), `p2`, `p3` (low), and so on.
- Before writing code, claim the issue or leave a comment to avoid duplicated work.

## 4. Contribution Workflow: From Issue to Merge

```
Issue confirmed → claim → branch from dev → implement and commit → test locally
   → push → open PR to dev → review (human + QA Agent) → CI green → merge into dev
   → next day 15:00 enters the test environment via daily build → 19:00 production
```

1. **Create your branch from `dev`**:
   ```bash
   git checkout dev
   git pull origin dev
   git checkout -b feat/issue-37-repo-template
   ```
2. **Implement and commit** (see [§5](#5-commit-message-conventions)).
3. **Run the local quality checks** (commands in [§7](#7-code-quality-requirements)) and make sure everything passes before you submit.
4. **Push and open a PR** targeting **`dev`**, and fill in the template in [§6](#6-pull-request-template):
   - what changed, why, how it was tested, and the related issue number.
5. **Wait for review**:
   - approval from the project owner (the owner in `MAINTAINER`, currently `@Jason7602`) or a maintainer;
   - Grape's own **QA Agent assists with review** by running tests and static checks automatically. It assists review but does not replace human approval;
   - address feedback on the **same branch**; do not keep editing a PR after it has been merged.
6. **Once CI is green and the review is approved**, a maintainer merges the PR into `dev` via a squash or merge commit.
7. After merge, wait for that day's `daily` build (15:00) to reach the test environment. **Contributors are encouraged to verify their change there** (checklist in [§8](#8-test-environment-based-on-the-daily-branch)).

> The only difference between collaborators and external contributors is whether they branch directly or fork: external contributors fork the repository and open a PR from `your-username/fork-branch` → `dev`. The rest of the flow is identical.

## 5. Commit Message Conventions

**Commit messages are written in English** and follow **Conventional Commits**, with an issue reference where applicable:

```
<type>(<scope>): <subject>

<body explaining what changed and why>
```

- Types: `feat`, `fix`, `refactor`, `docs`, `chore`, `style`, `test`, `perf`, `security`.
- The scope is optional and names the module or backend area. The subject is concise, lowercase, and starts with an imperative verb.
- **Reference the issue** (recommended): `fix(issue-37): fix template auth`.
- One commit does one thing; do not bundle unrelated changes.

```bash
# Usage example
git commit -s -m "feat(skill): add xxx skill description

Closes #37"
```

- **Sign-off (DCO)**: every commit ends with a `Signed-off-by` trailer:
  ```
  Signed-off-by: Your Name <your.email@example.com>
  ```
  (`git commit -s` adds it automatically; see [§17](#171-developer-certificate-of-origin-dco).)

Good and bad examples:

```
# Good
feat(skill): add xxx skill description
fix(issue-37): fix template auth
docs: add bilingual README
```

```bash
# Bad
# "update stuff", a huge commit mixing UI + DB + docs, no issue reference, no explanation
```

> Note: This section has long required English commit messages, which conflicts with the repository's established practice of Chinese commit messages. Issue #2547's QA re-review ruled that the Standards hard violation should be resolved by revising this documentation, leaving the established practice unchanged.

## 6. Pull Request Template

```markdown
## Related Issue
Closes #37

## What Changed
- Briefly describe ...

## Testing
- [ ] All local pytest tests pass (command in §7)
- [ ] New and changed code is covered
- [ ] Verified in the daily test environment after merging to dev

## Impact / Risks
- Affected Skills / Agents / configuration ...
```

## 7. Code Quality Requirements

| Item | Requirement |
|------|-------------|
| Unit tests | New and changed code must have tests |
| Test command | `python -m pytest tests/ -v` (by default `e2e_ui`, `integration`, and `engine_real` tests are excluded for determinism; run e2e_ui scenarios with `python -m pytest tests/ -m e2e_ui`) |
| Coverage | `python -m pytest tests/ --cov`; the current threshold is **line coverage ≥ 70%** (`.coveragerc` `fail_under=70`, to be raised once stable) |
| Code style | Match the surrounding code; do not introduce unused dependencies; never commit secrets (tokens and credentials belong in `.env` or config files, which are gitignored) |
| Security | Do not weaken authentication; never interpolate external input into SQL queries or shell commands (mind `.env.example` and `configs` permissions) |

CI runs lint, unit tests, the coverage gate, and a build on every push to a PR branch.

## 8. Test Environment (Based on the `daily` Branch)

- At 15:00 every day, `daily` is force-reset from `dev`, then **built and deployed to the test environment automatically**, and scenario tests are started.
- The test environment tracks `daily` only, **never feature branches**, so what is tested is "the build going into `main` tomorrow".
- Regression checklist:
  - [ ] The multi-Agent pipeline passes end to end (VOD → Issue → Coding → QA → SRE)
  - [ ] Key paths of the three main entry points (GitCode Webhook / Feishu / WebUI)
  - [ ] End-to-end scenarios for the new features in this release
  - [ ] Impact of data migrations or configuration changes (if any)

## 9. Daily Builds and Release Cadence

### 9.1 Prerelease Baseline and Release Snapshots

- Prerelease `a`/`b` versions are not admitted to the baseline (the default write path rejects them); `rc` versions may enter the baseline along the evolution line (the `formal_only` channel rejects all prereleases).
- Frozen release snapshots (`contracts/released/`, such as `2.2.0.json` and `2.3.0.json`) are written only when a version is promoted to a formal release and never exceed the current baseline. The watermark is derived as the highest `info.version` in the snapshot set and reconciled against `src/api/contract_versioning.py::PRODUCTION_VERSION` (single source of truth; see §9.4).

### 9.1b Daily 15:00: Build and Sync

1. **`daily` → `main`**: force-pushed by `grape_bot` (`main` matches the latest `daily` verified the previous day), without a PR.
2. **`main` → GitHub `main`**: synced to GitHub, the only source for external developers and weekly releases.
3. **`dev` → GitHub `dev`**: syncs the development trunk while keeping GitHub-side merges into `dev` open.
4. **`dev` → `daily`**: force-resets the daily build branch and deploys `daily` to the test environment, starting scenario tests.

### 9.2 Daily 19:00: Production Release

- Deploy that day's `daily` to production and tag it `daily-YYYY-MM-DD` for rollback.

### 9.3 Tuesdays 09:00: Weekly Release and Release Notes

1. Cut `grape_weekly-xx` from **GitHub `main`** (xx = week number).
2. Tag it and generate Release Notes (with Grape's `changelog-gen` Skill or by hand), linking the issues included in the release.
3. Archive: weekly branches may be kept on GitHub only; on GitCode, they are tracked by tag.

### 9.4 Contract Version Policy

The external contract's version (`info.version` in `/openapi.json`) has exactly one source of truth:
`src/api/contract_versioning.py::CONTRACT_VERSION`. Process entry points, contract aggregation, health probes, and deployment scripts must not carry their own copy of the version literal (`tests/api/test_contract_version_guard.py` scans all of `src/api/` and fails on any hit).

- **No version skipping**: a new version must be a valid successor to the production release snapshot (`help/api/openapi-baseline.json`). Skipping versions, such as `2.2.0 → 2.5.0`, is forbidden because the CLI would receive a spurious upgrade notice.
- **Prerelease suffix**: test-line contracts must carry an `a`/`b`/`rc` suffix (e.g. `2.3.0a1`); production contracts drop the suffix. The CLI uses the suffix to tell test contracts from production contracts, so no suffix means production.
- **Change notification entry point**: the contract root `x-changelog` lists the `added` / `removed` / `deprecated` entries relative to the production snapshot. Bumping the version and refreshing the baseline `help/api/openapi-baseline.json` must happen in the same release build.
- **Test contract channel**: prerelease contracts are available only through the test channel (the domain is injected per deployment environment; see the "契约版本与测试契约通道" section of `deploy/README.md`) and must not be served to production users.

Criteria and implementation: `src/api/contract_versioning.py` (`check_successor` / `is_prerelease`). CI gate: `tests/api/test_contract_version_guard.py`.

## 10. Critical Defect Hotfix Channel

**Grade the defect first, then choose the channel.** Only defects that "affect normal developer use" go through `daily`.

| Defect severity | Where to fix | Follow-up |
|-----------------|--------------|-----------|
| General defect (does not affect normal use) | `dev` | Regular PR → enters test/production with the next day's `daily` build |
| Critical defect (blocks development, causes a production outage, or risks data corruption) | `daily` | Fix is merged directly into `daily`; **also open a PR to `dev`** with the same fix |

```
Critical defect: main ─(bot force-push)─ daily ◀── hotfix/xxx (branched from daily, fixed directly)
                                               ▲
                                               └── open a PR to dev with the same commit (prevents the next force-push from reverting it)
```

- After fixing in `daily`, that day's 19:00 production release includes the fix. If the release window has already passed, a maintainer publishes it manually.
- **Do not open a PR to `main` just to get a fix in**: `main` does not accept PRs and is only force-pushed from `daily` by the bot.
- The back-PR to `dev` must match the fix in `daily` (the same change), so the next `dev → daily` refresh does not roll it back.

## 11. Permissions, Protection, and Automation

### 11.1 Default Responsibilities

| Role | Responsibilities |
|------|------------------|
| Maintainer (owner, see MAINTAINER) | Review and merge PRs, run daily builds and production releases, manage weekly releases and branch protection |
| Contributors | Feature and general-fix development (PR → `dev`); may help with critical fixes on `daily` |
| `grape_bot` | Force-push `daily → main`, sync GitHub `main`/`dev`, and force-reset `daily` at 15:00 daily |
| QA Agent (Grape) | Automated review assistance on every PR: tests, static checks, security scans |

### 11.2 Permissions and Protection

- `main`: **no PRs and no direct pushes**; only `grape_bot` may force-push. Branch protection is enabled.
- `dev`: accepts PRs; review is required (≥1 approval; the module owner in MAINTAINER can sign off), and a maintainer merges after CI is green.
- `daily`: only maintainers / `grape_bot` may force-push and merge hotfixes; not open to external PRs.
- `feat/*`, `fix/*`, and similar branches: contributors manage them freely, but merging must go through a PR.

### 11.3 Suggested Automation

- CI: PR pushes trigger lint, unit tests, coverage, and build; a `daily` build triggers test environment deployment and scenario tests.
- Scheduled jobs (`grape_bot` / scheduled pipelines): 15:00 force-push and sync, 15:00 test environment deployment, 19:00 production deployment, Tuesday 09:00 weekly release.
- Dependency update bot (optional): disable auto-merge; review DCO sign-off and semantics manually before merging to avoid mid-week failures.

## 12. Code of Conduct

We adopt the [Contributor Covenant 2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/) (see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)). In short:

- Be friendly, respectful, and stay on topic. No personal attacks, harassment, or discrimination.
- Resolve disagreements through public discussion and maintainer decisions; maintainers have the final say on merge disputes.
- Report violations privately to the maintainers rather than arguing in public.

## 13. Security Vulnerability Disclosure

**Do not report security vulnerabilities in a public issue** — that puts everyone at risk.

- Contact a maintainer (the owner in `MAINTAINER`) via GitCode direct message, or follow the instructions in `SECURITY.md`.
- Describe the impact, trigger conditions, steps to reproduce, and a suggested fix; **do not publish a proof of concept**.
- Maintainers will assess and fix the issue without disclosing details (shipping the fix in that day's production release or the next weekly release) and will credit reporters in the release notes.

## 14. Community and Support

- Main repository: [gitcode.com/grape-dev/grape](https://gitcode.com/grape-dev/grape); issues and discussions live in the repository's Issues section.
- Mirror: [github.com/grape-dev/grape](https://github.com/grape-dev/grape) (only `main` and `dev` are synced).
- Related repositories: official skills at `grape-dev/grape-skills`, project templates at `grape-dev/grape-template`.
- Feishu group: organizations running Grape can give feedback in their bound group.

## 15. FAQ

- **Which branch should my PR target?** Always `dev`; `main` does not accept PRs.
- **Why can't I open a PR to `main`?** `main` is the stable branch, force-pushed by `grape_bot` from `daily` at 15:00 daily, so external users always get a verified version.
- **How do I fix a critical bug?** Fix it in `daily` (can be merged directly) and **also open a PR to `dev`** with the same change.
- **Where do general bug fixes go?** `dev`; they enter test and production with the next day's `daily` build.
- **When will my change be live?** After merging to `dev`, it reaches the test environment at 15:00 the next day and production at 19:00.
- **How do I roll back a version?** The `daily` branch name is fixed; check out the `daily-YYYY-MM-DD` tag to roll back.
- **Where do I get weekly releases?** Every Tuesday 09:00, `grape_weekly-xx` is cut from GitHub `main` with Release Notes.
- **I changed code without claiming the issue first.** Mention it in the PR description; it will be settled during review.
- **Stuck?** Comment on the issue or PR and @mention a maintainer. Don't hesitate to ask.

## 16. Newcomer Path (Good First Issue)

1. Look for issues labeled `good-first-issue` (usually documentation, missing tests, small tools, or edge cases).
2. You can contribute without touching code: see [§17.4](#174-contributing-without-code).
3. Start small: a docs, test, or tooling PR is enough to get comfortable with the collaboration flow.

## 17. Contributor Notes

### 17.1 Developer Certificate of Origin (DCO)

We use the [**Developer Certificate of Origin (DCO)**](https://developercertificate.org/): every commit carries `Signed-off-by: <Name> <Email>` (`git commit -s`), certifying that you wrote the contribution or otherwise have the right to submit it under the project's license (MIT). Maintainers verify that every commit in a PR is signed off.

### 17.2 Copyright and License

Code is licensed under the repository's `LICENSE` (MIT). By contributing, you agree to distribute your contribution under that license.

### 17.3 Consistency Guidelines

- New documentation should be written in both English and Chinese, or at least in one of the two; terminology should match the README (Skill / Agent / Pipeline, etc.).
- Design documents live in `docs/` and are named `xxx-design.md`. Read the relevant design document before changing a large module.

### 17.4 Contributing Without Code

- **Documentation**: improve the README, fix design docs and comments.
- **Skills**: contribute new Skills to `grape-dev/grape-skills` (`skills/<agent_type>/<skill>/`; written in Markdown, no backend changes required) — a low-barrier, high-value way to contribute.
- **Project templates**: add one-click templates to `configs/project-templates.json`.
- **Bug reports**: clear reproduction steps and logs (see §3).
- **Test cases**: add coverage for edge cases (raising coverage is a direct contribution).
- **Community**: answer questions, write tutorials, and maintain non-code assets.

---

Questions? Open an issue or ask in the Feishu group. We look forward to your contributions and to welcoming you as a Grape contributor.
