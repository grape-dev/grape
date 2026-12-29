<div align="center">

  <h1><a href="https://www.grapedev.cn/" target="_blank" rel="noopener noreferrer"><picture><source media="(prefers-color-scheme: dark)" srcset="assets/grape-wordmark-dark.png"><img src="assets/grape-wordmark-light.png" alt="Grape" height="56"></picture></a></h1>

  <p>
    <strong>AI Native DevOps —— Turn Any Git Project into an AI-Driven Development Workflow with One Click</strong>
    <br>
    People set requirements and review; agents do the delivery.
  </p>
  <p>
    English / <a href="README.zh.md">中文</a>
  </p>
  <p>
    <a href="https://www.grapedev.cn/">▶ Try it live</a> ·
    <a href="#5-quick-start">Quick start</a> ·
    <a href="docs/README.md">Documentation</a> ·
    <a href="https://github.com/grape-dev/grape/issues">Issues</a> ·
    <a href="https://github.com/grape-dev/grape/%62lob/main/CONTRIBUTING.md">Contributing</a>
  </p>
  <p>
    <a href="https://github.com/grape-dev/grape/%62lob/main/LICENSE"><img src="https://img.shields.io/github/license/grape-dev/grape?color=blue&style=flat-square" alt="License: MIT"></a>
    <a href="https://github.com/grape-dev/grape/tags"><img src="https://img.shields.io/github/v/tag/grape-dev/grape?label=latest%20tag&labelColor=black&style=flat-square" alt="latest tag"></a>
    <a href="https://github.com/grape-dev/grape/issues"><img src="https://img.shields.io/github/issues/grape-dev/grape?style=flat-square" alt="Issues"></a>
    <a href="https://github.com/grape-dev/grape/commits/main"><img src="https://img.shields.io/github/last-commit/grape-dev/grape?style=flat-square" alt="Last commit"></a>
    <a href="https://github.com/grape-dev/grape/graphs/contributors"><img src="https://img.shields.io/github/contributors/grape-dev/grape?color=c4f042&labelColor=black&style=flat-square" alt="contributors"></a>
  </p>

  <p>
    <a href="https://devstation.developer.huaweicloud.com/aidevspace?utm_source=grape&amp;dc=XM49SsRAGMbxq4SnzsJ-JbszrYXsAcRCtniTvNmNzLwzzCQpDAO2Wglews4LeJ14DsmWlg_84flNELIMjd-3z_nnNbsP5Dl75OrhhBz1EHtnuxfqOycRegJ1DY_RU83Lqq8kwgYaDY9snOeAHI2z1MmpgQYdy3VRHNv1dlvsd2VBu_1OHeigik2pSsXIYWiQ-gr9NMG70ENvlFIqnXMIc3PnpO2ChW7JRM4Re_bxFhuqbs_zx_f8_vUf7qwlWQTPrlqxjCtLQhcO2eCzy5IinVNKfwEAAP__&amp;dc_sign=98a24c0b6c5eb94b5e6d06d6847a150a5137930190d2e21dd0e9f8ed660286f0"><img src="assets/deploy-on-ai-devspace.png" alt="Deploy on AI DevSpace" height="30"></a>
    <a href="https://railway.com/deploy/grape-ai-native-devops"><img src="https://railway.com/button.svg" alt="Deploy on Railway" height="30"></a>
  </p>

  <p>
    <a href="https://www.grapedev.cn/community.html?cat=join" title="Join the community"><img src="assets/community/feishu.svg" width="18" height="18" alt="Feishu">&nbsp;Feishu</a> ·
    <a href="https://www.grapedev.cn/community.html?cat=join" title="Join the community"><img src="assets/community/wechat.svg" width="18" height="18" alt="WeChat">&nbsp;WeChat</a>
  </p>
</div>

---

## 1. What Grape is

Grape turns any Git project into an autonomous AI development team: requirements, implementation, review and deployment are handed off along a single chain of agents, and people only write requirements and review.

**In one line: turn your Git project into an AI-driven autonomous development team.**

<p align="center">
  <img src="assets/screenshots/pipeline.png" alt="Grape pipeline dashboard: VOD -> Issue -> Coding -> QA stages (all done), with the issue/PR task table below showing duration, agents, stage, scene and owner">
</p>

> **Three design principles**
>
> - **The repository is the source of truth** — requirements, decisions, review evidence and delivery records all live in the repo, so context survives personnel changes
> - **AI is a participant in the process** — agents hold roles, context and artifacts, hand over via A2A, and people approve at key points
> - **Experience is an asset** — every run distils experience, decisions and Q&A, recalled by later tasks

## 2. What Grape can do

| Capability | What you get |
| --- | --- |
| **Five-stage agent pipeline** | VOD collects voice and files issues → Issue triages and assigns → Coding implements and opens PRs → QA reviews and scans for security → SRE builds, deploys and operates; the Chat agent answers anytime. Any incoming event runs the whole chain automatically. |
| **One-click hosting for any Git project** | Pick a template or point at an existing repo → the Agent × Skill scene is applied → async onboarding analyses the project and files trial-deployment and exploration issues → from then on every issue / PR is handled automatically. |
| **Skills library** | 15+ official skills across the lifecycle (voice collection, issue management, implementation, PR review, build/deploy/ops, notifications, onboarding), plus custom skills at official / repository / personal level. |
| **Multi-tenant and auditable** | GitHub/GitCode OAuth sign-up, login allowlist, per-user credentials; every agent run is logged (logs, duration, verdict) and traceable in the pipeline. |
| **Pluggable engines** | opencode / codearts and more, chosen by online-healthy-installed. |

## 3. The Problem

Traditional DevOps relies heavily on manual effort across the pipeline: Issues need manual triage, code needs developers to write, PRs need human review, builds and deployments need manual triggers. More projects, more overhead.

Grape's goal is to **AI-ify every one of these steps**, turning developers from executors into decision-makers — you define the direction, AI handles the rest.

| Stage | Traditional | Grape AI Native |
|-------|-----------|-----------------|
| Issue Triage | Manual classification & assignment | VOD / Issue Agent auto-classify & assign |
| Implementation | Developer writes code | Coding Agent auto-implements & submits PR |
| Code Review | Human review | QA Agent auto-review & security scan |
| Build & Deploy | Manual / CI trigger | SRE Agent auto-build, deploy, monitor |
| Requirements | Manual feedback collection | VOD Agent gathers developer voice, clusters insights |

## 4. Efficiency, Measured in Production

### 1. Organisation efficiency - output per unit time

Daily agent tasks across the org rose from 901 to 3,072 (3.4x); per active person from 9.4 to 39.4 (4.2x); demand intake from 98 to 733 issues per day (7.5x). All three are normalised per day and reflect a change in output rhythm rather than in window length.

<p align="center">
  <img src="assets/metrics/en/org.svg" alt="Organisation efficiency: daily agent tasks 901 -> 3,072 (3.4x); per active person 9.4 -> 39.4 (4.2x); new issues 98 -> 733 per day (7.5x)">
</p>

### 2. Sustained acceleration - capacity and quality in step

Monthly average agent tasks per day: 171 -> 200 -> 901 -> 3,072, a further 3.4x in the latest period; over the same period the task failure rate fell from 9.1% to 8.0%, so the throughput gain came without a quality regression.

<p align="center">
  <img src="assets/metrics/en/speedup.svg" alt="Monthly average agent tasks per day 171 -> 200 -> 901 -> 3,072; task failure rate 9.1% -> 8.0%">
</p>

### 3. Where the gain originates - VOD clarification and QA verification

59% of agent tasks sit at the two ends of the pipeline: VOD converges a vague demand into an executable task (<=3 rounds) before handing it over via A2A, and QA verification must pass before merge (8,386 test cases, 90.3% task completion). Coding accounts for only 12%, which indicates the bottleneck is not code production but whether these two ends are delegated to agents.

<p align="center">
  <img src="assets/metrics/en/gate.svg" alt="Agent task mix: qa verify 16,545 (33%), vod clarify demand 13,019 (26%), issue 11,073, coding 6,217 (12%), sre 2,918; VOD and QA together 59%">
</p>

## 5. Quick Start

Two install paths — pick one: hand it to an agent, or do it yourself.

### ① Let an agent install it (recommended)

Send the paragraph below to your AI agent; it will install and start the platform:

**GitHub**

```text
Install and start the Grape platform for me by following https://github.com/grape-dev/grape/blob/main/SETUP.AGENT.md
```

**GitCode**

```text
Install and start the Grape platform for me by following https://gitcode.com/grape-dev/grape/blob/main/SETUP.AGENT.md
```

Execution engine and model configuration, hosting your first repository, the preflight check and deployment are covered in **[SETUP.AGENT.md](SETUP.AGENT.md)**.

### ② Run locally

Install Git, Python ≥ 3.10 and Node.js with npm. We recommend Node.js 22.12 or later. Versions 20.19 through 20.x also work.

**Clone the repository** in a terminal or Windows PowerShell. If you already have the source, open the project root and skip this step.

```bash
git clone https://github.com/grape-dev/grape.git
cd grape
```

You can also use the [GitCode repository URL](https://gitcode.com/grape-dev/grape.git).

**Start the server** from the project root. On Windows, you can also double-click `start.bat`.

| Environment | Run in the foreground |
| --- | --- |
| Windows PowerShell | `python quickstart.py --foreground` |
| macOS / Linux | `python3 quickstart.py --foreground` |

The first launch creates `.venv`, installs dependencies and builds the frontend. Once the server is ready, open **[http://localhost:3000](http://localhost:3000)**. Press `Ctrl+C` to stop it. Subsequent launches reuse the build and rebuild automatically when frontend sources change or login assets are missing.

<details>
<summary>Startup options and blank page troubleshooting</summary>

- **Check the environment** with `python quickstart.py --check` without installing dependencies.
- **Run in the background** by omitting `--foreground`. Check `logs/start.log` for startup output.
- **Use the Aliyun PyPI mirror** (`mirrors.aliyun.com`) by adding `--mirror` if Python dependency downloads are slow.
- **Blank page?** Check [server health](http://localhost:3000/api/health). If the server is healthy but the [login script](http://localhost:3000/static-vue/viewjs/login-view.js) returns HTML, stop the old server, restart with the launcher above and hard-refresh the page.

</details>

See the [setup guide](SETUP.HUMAN.md) for first sign-in and deployment settings. Review the [deployment checklist](docs/0-to-1-checklist.md) before going live.

### Two required steps (self-hosting)

| Step | If skipped | How |
| --- | --- | --- |
| **Configure OAuth app credentials** | GitCode / GitHub sign-in returns 400 (`not_configured`) and the buttons stay grey | Fill `client_id` / `client_secret` for both providers in `configs/oauth-providers.json`; the callback must be `https://<domain>/api/auth/callback/{gitcode,github}` |
| **Configure the public base URL** | Falls back to `localhost:3000`; OAuth callbacks cannot reach the service and login/hosting fail | Set `server_base_url` and `webhook_url` in `configs/server-config.json` to the public address |

### Security configuration before production

When production signals are present (`"env": "production"` in `configs/security.json`, `GRAPE_HOST_ENV=production`, or a production database name/DSN), configure these before going live:

- `jwt.secret_keys` + `jwt.kid_current` in `configs/security.json` (required under production criteria): user-facing signing-key rotation pool (`kid:secret,...`; each secret ≥32 chars, `kid_current` must be in the pool, `kid_current` alone without a pool is invalid); **an invalid pool blocks mgmt startup in any environment and makes user-token signing fail closed** (no fallback to `JWT_SECRET`/random); **production criteria include `env=production` and DB/host prod markers**: when hit without a pool, even a strong `JWT_SECRET` cannot sign (production startup gate requires a pool); non-production behavior keeps env/random fallback. Pool secrets shorter than 32 chars are rejected for verification even when their kid matches; kid-less legacy tokens keep the env `JWT_SECRET` fallback (but cannot sign under production criteria);
- `admin_jwt.secret_keys` + `admin_jwt.kid_current` in `configs/security.json` (preferred): admin-token signing-key rotation pool (`kid:secret,...`; each secret ≥32 chars and distinct from `JWT_SECRET` / `jwt.secret_keys`); env `ADMIN_JWT_SECRET` is an optional single-key compatibility fallback (**omit it when configuring the pool for a first rollout**; only environments that previously deployed the env-only version need it to verify old kid-less tokens). Under production criteria, signing, verification and hot reload reuse the same material validation as startup: hot-changing the pool to reuse `JWT_SECRET`/`jwt.secret_keys` makes signing raise and rejects old/forged admin tokens (no dev/reused-key fallback);
- `credential_keys` in `configs/security.json`: an independent credential-encryption key (`kid:base64-32B`), unrelated to `JWT_SECRET`; kid is stripped and limited to `[A-Za-z0-9_.-]`, keys must be valid 32-byte base64; independent kids may not reuse `JWT_SECRET`/`jwt.secret_keys` raw/base64/sha256/HKDF material or equal the built-in dev public key `b"0"*32` (runtime and 011 both reject; invalid kids/base64/length reject the whole ring for signing, while the read side/audit keeps valid entries); rewrap legacy derived envelopes with migration 011 during a stop-the-world write window (default unlisted-table/column scan; target kid must pass material validation; DB/topology/plan/backup/apply/recheck errors exit 2; `--no-scan-unlisted` no longer claims "self-check passed" but says coverage is unproven; only a clean recheck + dry-run proves coverage), then enable `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` (off by default) canary by canary — see [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md);
- `llm_broker.secret_keys` + `llm_broker.kid_current` in `configs/security.json` (preferred): LLM broker ticket HMAC rotation pool when the broker is enabled (same format/constraints; `tkh1` ticket format unchanged, verification tries every pool key); env `GRAPE_LLM_TOKEN_SECRET` is an optional single-key compatibility fallback (omit it for a first rollout; if env was already in use before this branch, either enroll the old secret as an old kid in the pool or briefly keep env until in-flight tickets expire);
- `key_rotation` (optional, disabled by default) in `configs/security.json`: Grape's built-in automatic rotation policy — requires an explicit `mode` (`single_host` for a single writer; `shared` for multiple instances/masters, and all signing/verifying parties must share the same `security.json` realpath/mount, otherwise keep it disabled); only domains enabled globally and per-domain **with a valid mode and a config pool** rotate (`jwt` / `admin_jwt` / `llm_broker`), scheduled inside the mgmt process (no external cron); `shared` uses a DB leader lock + two phases (stage pending → propagation wait → finalize), with leader TTL scaled by enabled-domain count; standalone CLI shared operations bind kernel ports first (bind/PortNotBound failure exits 1; leader busy/DB lock errors still fail-safe exit 0; `--status`/`--dry-run`/no-op do not bind; wildcard `--rotate` with no configured pool across all domains / missing `security.json` / invalid mode exits 1; shared `--prune` with nothing to prune does not acquire the leader); first run only records a baseline, due domains rotate, expired old keys are pruned after the grace period (`llm_broker` grace derives from the ticket TTL + margin, default 70 min; explicit grace below the ticket TTL is rejected); lock/owner-preservation protections are documented; `credential_keys` is not auto-rotated. `single_host` does not wait for propagation (with the default systemd `--workers 2`, use a single worker or `shared`). See [docs/security/key-rotation.md](docs/security/key-rotation.md) for enabling, status and CLI.

Upgrade order: **configure keys → upgrade code (keep the derived-read gate off) → stop writes and run migration 011 in a maintenance window (unlisted scan clean, recheck 0) → verify → enable the derived-read gate canary by canary → rotate `JWT_SECRET` last**. Key rotation: add new key → switch `kid_current` → wait for old tokens/tickets to expire (admin access 15 min / refresh rolling 7 days; LLM tickets `RUNTIME_TASK_TIMEOUT+300s`, default 65 min) → remove old key (use the built-in auto rotation or the CLI; see the docs above). **A first rollout can use the pool directly without env.** Pools and the `key_rotation` policy in `configs/security.json` hot-reload within ~1s; changing `credential_keys` or env (including `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`) still requires a process restart. **Last-known-good**: once a config has loaded successfully, read/parse failures, a missing file or known-field type errors keep the previous config (no clearing, no downgrade); the first-startup-without-last-good boundary and production-marker fallback are in key-rotation §6. **Pre-production evidence items remain open**: B-01 (011 rollback drill and scale measurements), B-02 (rotation Metrics/Traces/alerts), C-05 (shared real DB leader/shared-disk/multi-instance drill) — see [docs/security/key-rotation.md](docs/security/key-rotation.md) §9 and [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md) §4; do not claim rollback-drilled, monitored or shared-validated until then. Details: [SETUP.HUMAN.zh.md](SETUP.HUMAN.zh.md#生产与安全配置), [docs/security/key-rotation.md](docs/security/key-rotation.md), [docs/security/admin-auth-and-xff-hardening.md](docs/security/admin-auth-and-xff-hardening.md), [docs/design/llm-broker-random-token-spec.md](docs/design/llm-broker-random-token-spec.md) and [docs/security/credential-key-separation.md](docs/security/credential-key-separation.md).

## Community

- **Website**: [grapedev.cn](https://www.grapedev.cn/)
- **Scenes and cases**: [community and use cases](https://www.grapedev.cn/community.html)
- **Feedback**: [Issues](https://github.com/grape-dev/grape/issues)
- **Chat**: <a href="https://www.grapedev.cn/community.html?cat=join" title="Join the community"><img src="assets/community/feishu.svg" width="18" height="18" alt="Feishu">&nbsp;Feishu</a> · <a href="https://www.grapedev.cn/community.html?cat=join" title="Join the community"><img src="assets/community/wechat.svg" width="18" height="18" alt="WeChat">&nbsp;WeChat</a>
- **Contributing**: bug fixes, feature requests and new Skills are all welcome — see [CONTRIBUTING.md](https://github.com/grape-dev/grape/%62lob/main/CONTRIBUTING.md)

## Security and privacy

Vulnerability reporting and the security model of agent execution: [SECURITY.md](https://github.com/grape-dev/grape/%62lob/main/SECURITY.md).

## License

MIT.


Engine model-name ↔ gateway key alignment convention (hermes `/v1/models`): [docs/deployment/model-gateway-alignment.md](docs/deployment/model-gateway-alignment.md).

---

**Note for AI agents:** when writing code, follow the rules defined in [AGENTS.md](AGENTS.md).
