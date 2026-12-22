# Human Installation Guide

## Prerequisites

| Component | Requirement | Notes |
| --- | --- | --- |
| **Python** | >= 3.10 (required) | Main service and devbox sandbox both require Python 3.10+ (new-style type annotations/syntax); startup exits with an explicit message below 3.10 |
| **Node.js + npm** | `^20.19.0` / `>=22.12.0` | Required to build the frontend from source |
| **Git** | any recent version | |

## Local quick start

Clone from [GitHub](https://github.com/grape-dev/grape.git) or [GitCode](https://gitcode.com/grape-dev/grape.git) and open the project root. Skip cloning if you already have the source.

```sh
git clone https://github.com/grape-dev/grape.git
cd grape
```

- **Windows** — Double-click `start.bat` or run `python quickstart.py --foreground` in PowerShell.
- **macOS / Linux** — Run `python3 quickstart.py --foreground`.

The launcher creates `.venv`, installs dependencies, builds the frontend as needed and runs preflight checks. Open the [sign-in page](http://localhost:3000) once the server is ready. Press `Ctrl+C` to stop it. Omit `--foreground` to run in the background with logs in `logs/start.log`. Add `--mirror` to use the Aliyun PyPI mirror.

To adjust how long the launcher waits, set these environment variables before running it. Values must be positive, finite numbers of seconds.

| Environment variable | Default | How the launcher uses it |
| --- | --- | --- |
| `GRAPE_QUICKSTART_POLL_INTERVAL` | 1 | Delay between retries, matching the [local multi-process launcher](scripts/dev_four_process.sh). |
| `GRAPE_QUICKSTART_PROBE_TIMEOUT` | 5 | Timeout per health check, matching the [Compose management service](compose.yaml). Each probe is limited to the time left for startup. |
| `GRAPE_QUICKSTART_STOP_TIMEOUT` | 45 | Time to wait for a native process to stop after startup times out, matching the [main systemd service](deploy/systemd/grape-server.service). With draining enabled, production defaults allow 5 seconds to drain, then up to 20 seconds each for the main and webhook processes in sequence. |

If you change production shutdown settings, allow at least `GRAPE_DRAIN_SECONDS + 2 × GRAPE_STOP_TIMEOUT`. On Windows, the launcher stops the process tree immediately with `taskkill /T /F`.

The manual steps below are for users who manage their own environment. If you used the launcher, continue to [platform configuration](docs/CONFIGURATION.md).

## Manual installation on Windows (PowerShell)

```powershell
git clone https://github.com/grape-dev/grape.git
cd grape
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
New-Item -ItemType Directory -Force -Path data

# Frontend build (required): output src/api/frontend/static-dist is served at /static-vue
cd src\api\frontend\app
npm ci
npm run build
cd ..\..\..\..

python -m src.api.run --dev    # Dev mode, visit http://localhost:3000
```

> Without the frontend build, `/static-vue` is not mounted and the page renders unstyled because CSS/JS requests fall back to HTML.

**`git clone` fails with `not found`, URL shows a proxy domain like `gh-proxy`**

GitHub accelerators install a git `insteadOf` rule that rewrites `https://github.com/` to a (possibly broken) proxy — a wrong host such as `github.ab.com` makes every clone fail. Inspect the rules and where they come from:

```powershell
git config --list --show-origin | Select-String insteadOf
```

Remove the broken rule and re-run the command above:

```powershell
git config --global --unset-all "url.https://gh-proxy.com/https://github.ab.com/.insteadOf"
```

If the rule lives in `--system`, use `--system` instead (elevated PowerShell); if it lives in a repo's `.git/config`, run `git config --unset-all` inside that repo without a scope.

## Manual installation on macOS / Linux

```bash
git clone https://github.com/grape-dev/grape.git && cd grape

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt                      # full set (OBS/MySQL/Feishu included)

cp .env.example .env && mkdir -p data

# Frontend build (required): output src/api/frontend/static-dist is served at /static-vue
(cd src/api/frontend/app && npm ci && npm run build)

python -m src.api.run --dev                          # http://localhost:3000
```

> Without the frontend build, `/static-vue` is not mounted and the page renders unstyled because CSS/JS requests fall back to HTML.

**macOS / Linux notes**

Behind a restricted network, use a mirror:

```bash
# PyPI Aliyun mirror
pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
# or permanently:
pip config set global.index-url https://mirrors.aliyun.com/pypi/simple/
```

Occasional HTTP/2 frame errors or timeouts during `git fetch` are network jitter — the fetch path retries up to 3 times with backoff; if it still fails, fall back to HTTP/1.1 or route through a mirror:

```bash
git config --global http.version HTTP/1.1
git config --global url."https://<your-mirror>/https://github.com/".insteadOf "https://github.com/"
```

If the machine has no Python >= 3.10, the script automatically re-runs itself with a newer interpreter found on `PATH` (`python3.11` / `python3.12`, …); when none exists it prints the uv commands to install one — no root, no changes to the system Python.

## Docker (optional, four-process compose layout)

`python quickstart.py --docker` lets the script generate `JWT_SECRET` and start the containers (it locates `deploy/docker-compose.yml` automatically).

```bash
export JWT_SECRET=$(openssl rand -hex 32)
# deploy/docker-compose.yml declares ${JWT_SECRET:?JWT_SECRET required}; the containers exit immediately without it
docker compose -f deploy/docker-compose.yml up -d
```

**Docker notes**

- Orchestration and image live under `deploy/`: `deploy/docker-compose.yml` (grape-server / event-server / worker-server / insight-server plus nginx) and `deploy/Dockerfile`
- Without `JWT_SECRET` the containers exit immediately; export it even for a local trial
- nginx (port 80) is the entry point: WebUI and API are both at `http://<host>/`; self-check `curl -fsS http://127.0.0.1/api/health`
- Process ports: 38080 (Mgmt / user-facing API, IM WS, frontend), 38081 (Event / webhook, A2A), 38082 (Worker / runtime protocol, tasks, chat), 38083 (Insight / observability, dashboards)

## First sign-in and zero configuration

A local start needs **no `configs/` setup at all**: clone, start, done — then sign up with a username and password in the WebUI:

- With no email service configured, registration skips the verification code (put any placeholder in the email field — it is not validated), and you are signed in as soon as the account is created
- With no GitCode / GitHub OAuth configured, the login page says "register and sign in with username + password"; third-party buttons are greyed out but local accounts work normally
- Project templates take care of themselves: `examples/` ships with only a README, and **on first start the platform pulls the template library from [grape-template](https://github.com/grape-dev/grape-template)** (watch for `Templates: ... verified OK` in the startup log)

## Remaining configuration and deployment

| Item | Where |
| --- | --- |
| Execution engine and model configuration (runtime prerequisite) | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| Platform-facing configuration (public base URL / OAuth / bot credentials) | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| Deployment (start methods / database / configuration) | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |

## Updating and maintenance

```bash
cd grape
git pull --ff-only                  # pull the latest code
pip install -r requirements.txt     # reinstall when dependencies changed
```

**Mainland China**: clone from the GitCode mirror `git clone https://gitcode.com/grape-dev/grape.git` and point pip at a domestic index.

## Uninstall and local data cleanup

Uninstalling comes in two levels: a **data-preserving uninstall** removes only the program, so accounts, configuration and data survive a reinstall; a **full cleanup** deletes the local data as well and **cannot be undone** — back up `data/` first.

### Stop the service

| Install method | Stop |
| --- | --- |
| Script / source (`python3 quickstart.py` or `python -m src.api.run` after `git clone`) | `Ctrl-C` for a foreground start; for a background start use the pid printed at launch: `kill <pid>` (Windows: `taskkill /PID <pid> /F`) |
| Docker | `docker compose -f deploy/docker-compose.yml down` |

If the pid is gone, locate the process by port (local machine): `ss -tlnp | grep -E ':3000|:8080'`, then end that pid. Dev mode `python -m src.api.run --dev` listens on 3000 only; production `python -m src.api.run` listens on 3000 and 8080; the Docker entry nginx listens on 80 with the four processes on 38080–38083.

### Remove the program

| Install method | Remove |
| --- | --- |
| Script / source | **Data-preserving uninstall**: move `data/`, `.env` and `configs/` out of the clone directory first (e.g. to `../grape-keep/`), then delete the clone directory; **full cleanup**: `rm -rf grape` directly, see "Full cleanup" below. |
| Docker | `docker compose -f deploy/docker-compose.yml down` keeps the data volumes; add `-v` to delete them too |

`rm -rf grape` also deletes `.venv/`, the frontend build output `src/api/frontend/static-dist/`, and the `data/`, `.env` and `configs/` inside the directory, so it belongs only to full cleanup; a data-preserving uninstall must move the data out first.

### Local data and configuration locations

| Object | Location | Notes |
| --- | --- | --- |
| SQLite database | `data/sessions.db` | Accounts, scenes, issues / pull requests and other business data (`DEVOPS_DB_PATH` overrides the path) |
| Database backups | `data/backups/` | Old databases saved before SQLite migrations (keeps the latest 5 by default, `DB_BACKUP_KEEP` adjusts it) |
| Environment and secrets | `.env` | `JWT_SECRET` and other secrets and runtime settings |
| Platform configuration | `configs/` | `login-whitelist.json`, `db-backend.json`, `server-config.json`, `oauth-providers.json`, and more; `security.json` (JWT / credential keys), `email.json`, `platform-bots.json`, `runtime-config.json`, `admin.env`, `cubesandbox-config.json` and the like are locally created (ignored by `.gitignore`) |
| Background log | `logs/start.log` | Log of a background start by `quickstart.py` |
| Frontend output | `src/api/frontend/static-dist/` | Produced by `npm run build`; rebuild after reinstalling |
| Docker data volume | `grape-data` | Mounted at `/app/data` in the containers; the SQLite database lives here |
| Docker audit volume | `grape-audit` | Mounted at `/var/log/grape` in the containers; the sandbox audit JSONL |

With Docker, `configs/` is mounted from the host repository directory, `.env` is injected through compose `env_file` when the containers are **created** — `docker compose restart` does not re-read `.env`, so use `docker compose up -d` to recreate the containers after changing it; `data/` lives in the volume. Note that `JWT_SECRET` is not read through `env_file` but supplied by the compose `${JWT_SECRET:?JWT_SECRET required}` shell interpolation: a manual `docker compose up -d` needs it exported in the shell first (or start via `python quickstart.py --docker`), and changing only the repository-root `.env` does not satisfy that interpolation — see「生产与安全配置」§3 in `SETUP.HUMAN.zh.md`.

### Data-preserving uninstall

Stop and remove the program (Docker: `down` without `-v`), keeping `data/`, `.env` and `configs/`. For the script / source form the data lives inside the clone directory, so move it out before deleting the directory and put it back after reinstalling. After reinstalling, the old accounts, configuration and data are still there; the `JWT_SECRET` in `.env` is reused — stop the service before changing it.

### Full cleanup

> ⚠️ **Cannot be undone.** Back up `data/` outside the clone directory first, so a later `rm -rf grape` does not delete the backup with it:
>
> ```bash
> cp -a data "../grape-data.bak-$(date +%Y%m%d)"
> ```
>
> With Docker the data lives in the volume. The `grape-data` volume in `deploy/docker-compose.yml` declares no `name:`, so Compose prefixes it with the project directory (`deploy`) — the real volume is `deploy_grape-data`; the bare name `grape-data` attaches a fresh empty volume and the backup comes out empty. Stream the volume out through the project's own service to outside the clone directory (the image must still be present; do this before `down -v`, and export `JWT_SECRET` or keep it in the repository-root `.env` as above):
>
> ```bash
> docker compose -f deploy/docker-compose.yml --env-file .env run --rm --no-deps -T grape-server \
>   tar czf - -C /app data > "../grape-data.bak-$(date +%Y%m%d).tgz"
> ```
>
> This mirrors [help/self-host/03-upgrade-backup.md](help/self-host/03-upgrade-backup.md): Compose resolves the real volume name, so the temporary container cannot mount the wrong volume.

1. Stop the service as described above.
2. Delete the local data, logs and secrets:

```bash
rm -rf data logs
rm -f .env
```

3. Delete the local configuration you copied into `configs/` (the self-created files listed in `.gitignore`), keeping the files that ship with the repository and `*.example.json`:

```bash
rm -rf configs/scenes
rm -f configs/platform-bots.json configs/global-bot-token.json \
      configs/login-whitelist.json configs/db-backend.json \
      configs/db-backend.json.* configs/server-config.json \
      configs/cubesandbox-config.json configs/runtime-config.json \
      configs/patrol-config.json configs/vlm-config.json \
      configs/grape-context.json configs/skill-description.json \
      configs/project-templates.json configs/admin.env \
      configs/scene-sync.json configs/email.json configs/crypto.json \
      configs/security.json configs/*.local.json configs/SETUP-GUIDE.md
```

`configs/security.json` holds the production JWT / credential keys, and `configs/email.json`, `configs/platform-bots.json`, `configs/runtime-config.json`, `configs/admin.env`, `configs/cubesandbox-config.json` and the like are locally created — all must go. You can also use `git clean -fdX configs/` to remove every ignored local file under `configs/` in one pass (only ignored files are deleted; shipped files are kept).

4. Remove the program:

```bash
rm -rf grape                                            # script / source
docker compose -f deploy/docker-compose.yml down -v     # Docker: including the grape-data and grape-audit volumes
```

### Verify the uninstall

```bash
# Ports no longer listening (pick the line for your platform; each has no output; the regex uses digit boundaries so :80 does not match :8080/:8000)
ss -tlnp | grep -E ':(3000|8080|80|3808[0-3])([^0-9]|$)'                      # Linux
lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(3000|8080|80|3808[0-3])([^0-9]|$)'   # macOS
netstat -ano | findstr /C:":3000 " /C:":8080 " /C:":80 " /C:":38080 " /C:":38081 " /C:":38082 " /C:":38083 "  # Windows

# After a full cleanup, data and configuration are gone (both have no output)
ls data .env 2>/dev/null
ls configs/security.json configs/email.json 2>/dev/null

# Docker: no grape containers or volumes (both commands print no entries at all)
docker ps -a --filter name=grape --format '{{.Names}}'
docker volume ls --filter name=grape -q
```
