# Context E2E

This suite exercises the Agent Context Interface (ACI) end to end against a real
MySQL instance, mock Git and OpenAI-compatible LLM endpoints, and the mgmt and
event processes in the compose stack from `compose.e2e.yaml`.

Run from the repository root:

```bash
python3 e2e-tests/context/run_e2e.py
```

`run_e2e.py`:

- creates a temporary copy of `configs/platforms/gitcode.json` pointing at the
  compose mock services (`mocks:19012`), so the repository config files are not
  modified;
- starts MySQL, the mock services, mgmt (`src.api.grape_server:app`) and event
  (`src.api.grape_event_server:app`) from `compose.e2e.yaml`;
- resets the isolated `context_e2e` database, seeds users, API keys, webhook
  secret and bot credentials;
- drives a signed GitCode webhook through the real event process, waits for the
  mgmt context scheduler to publish versioned issue context, and exercises the
  ACI HTTP endpoints and governance flows;
- tears the compose project down on exit.

Supported environment overrides:

- `CONTEXT_E2E_IMAGE` — mgmt/event image (default `grape-mgmt:latest`)
- `CONTEXT_E2E_PYTHON_IMAGE` — image used to run `mock_server.py`
- `CONTEXT_E2E_CONFIGS_DIR` — pre-prepared configs directory with the gitcode
  card pointing at `mocks:19012`
- `CONTEXT_E2E_MYSQL_PORT`, `CONTEXT_E2E_MGMT_PORT`, `CONTEXT_E2E_EVENT_PORT`
- `CONTEXT_E2E_PROJECT` — compose project name (default `context-e2e`)
- `CONTEXT_E2E_KEEP=1` — keep the stack running for inspection on failure

Credentials and keys are generated at runtime unless supplied through the
environment; the compose file has no plaintext defaults.

The suite verifies:

- signed webhook ingress, deduplication, cross-domain delivery ingestion and
  issue job publication;
- resolve, read, search, assemble, navigate, cite, materialize, changes,
  verify and audit;
- upload, idempotent replay and idempotency conflict;
- approval request/review separation and self-approval denial;
- redaction across versions, restore redaction, claim state transitions;
- non-member isolation, ceiling clamping and ceiling enforcement;
- protocol primitive denial for ordinary callers, upload, retire and kind-owned unit protection;
- HTTP API authentication paths.
