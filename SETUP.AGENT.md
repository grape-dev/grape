# Agent Installation and Configuration Guide

## Hand it to an agent

Copy the whole block below to your coding agent (Claude Code / Codex / Cursor / opencode …); it will clone, install dependencies, start the service and verify it:

```text
Please clone the repository this SETUP.AGENT.md was read from — https://gitcode.com/grape-dev/grape — and verify that the service is reachable (trial mode: no OAuth, mail service or external database).
Pre-check: verify Git, Python >= 3.10, Node.js (^20.19.0 or >=22.12.0) and npm. If a requirement is missing, stop and report it without changing the system environment.
Startup: from the repository root, run python quickstart.py --native (use python3 on macOS or Linux). The launcher prepares the environment, builds the frontend as needed and starts the service in the background. Check logs/start.log if startup fails.
Templates: if configs/project-templates.json or examples/ template directories are missing, run python scripts/sync_templates.py (python3 on macOS or Linux) before startup; the server also auto-syncs templates on startup and logs missing files, reasons and the recovery command.
Verification: send HTTP GET requests to http://localhost:3000 and check that /api/health returns 200, /readyz returns checks.templates=ok, /static-vue/assets/css/app.css returns 200 with text/css and /static-vue/viewjs/login-view.js returns 200 with application/javascript or text/javascript. HTML in place of CSS or JavaScript means the frontend is unavailable.
When the service is up, tell me; I will register the account. Report every step; on failure, stop and quote the command and the full error — do not retry silently and do not switch approaches on your own.
```

> This guide is published on both hosts; use the clone URL of the host you read it from — GitHub `https://github.com/grape-dev/grape` · GitCode `https://gitcode.com/grape-dev/grape`.

Acceptance: `curl -s http://localhost:3000/api/health` returns 200. Account registration is done by a person on the page.

## Host your first repository

| Step | Expected result | Troubleshooting |
| --- | --- | --- |
| Workspace → Repositories → join and host | Hosting confirmation; the repository becomes managed | 403 → use the repository **owner's** credentials, or grant the bot admin rights; 502 → retry later, or use "repair hosting" to self-heal |
| Open the repository workspace → dispatch an issue / task | The agent starts and a task card appears | Check the server log |

Platform credentials can also be filled in the admin console `http://<host>/admin` (separate login; the first deployment account is `admin` / `admin123`, changeable via `GRAPE_ADMIN_PASSWORD` before startup, and the first login prompts a password change) under Config Center → Platform Credentials — saved changes take effect immediately because they are written to the database, which is authoritative; the whitelist lives under User Management → OAuth Login Whitelist and is off by default. The one thing the console cannot control is the OAuth **callback URL**, which comes from `server_base_url` / `webhook_url` in `configs/server-config.json`.

## Preflight check (optional)

```bash
python scripts/doctor.py                  # pre-install check (Python version / deps / config / ports / DB / frontend build + static Content-Type)
curl -s http://localhost:3000/api/health  # health check (includes base-URL configuration state)
```

## Project templates (source install)

Official project templates live in `https://gitcode.com/grape-dev/grape-template.git` and are synced into `configs/project-templates.json` and `examples/` (8 local templates and their files). Run the sync from the repository root; the same Python command works on Windows and Unix without bash:

```bash
python3 scripts/sync_templates.py   # macOS / Linux
python scripts/sync_templates.py    # Windows
```

Set `TEMPLATES_REPO` and `TEMPLATES_REF` to use a mirror or pin a tag/commit. The sync is idempotent. The server also runs it at startup when templates are missing; if Git or network access is unavailable the sync logs the reason and the recovery command, and startup continues with `checks.templates` degraded.

Verify:

```bash
curl -s http://localhost:3000/readyz
```

`checks.templates` is `ok` when `configs/project-templates.json` is parseable and every local template declared in the registry has its `examples/<id>` directory.

Recovery: when `/readyz` reports `missing: configs/project-templates.json`, `missing: examples/<id>` or `invalid: <parse error>`, run the sync command above and check `/readyz` again. `checks.templates_recovery` and the startup log carry the same recovery command (`python scripts/sync_templates.py`).

## Remaining configuration and deployment

| Item | Where |
| --- | --- |
| Execution engine and model configuration (runtime prerequisite) | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| Platform-facing configuration (public base URL / OAuth / bot credentials) | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| Deployment (start methods / database / configuration) | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
