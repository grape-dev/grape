# grape-context E2E

This suite runs the grape-context flow in an isolated Docker Compose stack with MySQL, the mgmt process, the event process, a second scheduler process, and a local mock that serves a GitHub-style Git API, smart HTTP git repositories, an OpenAI-compatible LLM endpoint, and a task-table worker simulator. The runner builds `grape-e2e-mgmt:e2e` and `grape-e2e-event:e2e` from the working tree, starts the stack under the `grape-context-e2e` project, seeds a user API token and a managed repository webhook secret, and drives the real HTTP, database, task-table, and git surfaces. Webhooks enter through the existing platform `/webhook/{provider}` endpoint with normal signature verification; the event process only delivers the raw event to the management inbox, and the management process executes the engine.

Run it from the repository root:

```bash
python3 e2e-tests/grape-context/run_e2e.py
python3 e2e-tests/grape-context/run_e2e.py --skip-build
python3 e2e-tests/grape-context/run_e2e.py --keep
```

By default a successful run removes the compose containers, volumes, `grape-e2e-*` images, and `.work/` directory. `--skip-build` reuses existing e2e images, `--keep` leaves the stack and generated files for inspection after a pass, and a failed run also leaves the stack running with the cleanup command printed.

The suite verifies:

- admin authentication, input validation, target configuration, and signature verification on the existing platform webhook endpoint, with delivery handoff to the management inbox;
- webhook-triggered evaluation, generation, and publish, including comment quotes and replies;
- image fetch security markers for private addresses, disallowed hosts, and non-HTTPS URLs;
- content-hash duplicate skipping, force refresh, source content changes, and the minimum regeneration interval with force bypass;
- transient source and extractor failures with backoff retry, and pausing scheduling while a target is disabled;
- publish retry after a merge failure without re-extraction, reuse of the open rolling-branch pull request, and lock contention;
- distributed lock renewal during a slow publish and lock release afterwards;
- consolidation failure deferral and background retry;
- governance detection and repair of tampered unit and aggregate files;
- evolution decisions, fail-closed handling of an unsupported manifest schema, incremental rebuild on configuration fingerprint changes, and restored state;
- source deletion dropping queued work without removing published files or manifest entries;
- worker extractor backend extraction and aggregation through real `agent_tasks` rows, with the task result written back and polled by the adapter;
- concurrent source-change races during generation and unchanged-source skips preserving the newer trigger through lease-guarded queue updates;
- concurrent webhook, admin refresh, and due-scan requests across processes with a second scheduler process, including queue upsert races, publisher serialization, and aggregate consolidation;
- final manifest/file hash integrity, Prometheus metric exposure, management audit rows, interface and scheduler logs, and checks that generated tokens and secrets do not appear in container logs.

Prerequisites are Docker with Compose v2.1.1 or newer, the release that introduces `up --wait`, including the v2.29 line where a disabled healthcheck is treated as missing (verified with Docker 26.1.4 and Compose v2.29.7), plus `openssl` on the host. Every service declares a real healthcheck: `mock` is probed at `http://127.0.0.1:8000/health` and `scheduler2` at `http://127.0.0.1:18080/health`. Runtime files live in `e2e-tests/grape-context/.work/` (ignored by git) and are removed after a successful cleaned run.
