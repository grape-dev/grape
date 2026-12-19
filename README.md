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
