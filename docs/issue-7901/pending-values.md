# Issue #7901 Pending Values

## Kind field list duplication

The notification kind set (`task`, `awaiting`, `pending_review`, `done`,
`error`, `handoff_alert`, `pipeline_failed`) is intentionally mirrored across
the runtime facade (`notify_pref.py`), bot command labels/aliases
(`handler_async.py`), API schema (`mgmt/routes/im.py`, `mgmt/public/__init__.py`),
SQL DDL/migrations, and the Web settings form (`SettingsView.vue`).
Adding or removing a kind requires updating all of these surfaces together.
A single shared registry across Python, SQL, and Vue layers is deferred to
avoid introducing cross-layer code generation in this change.

## grape-cli follow-up (cross-repo)

The new user-facing API endpoints (`GET/PUT /api/im/notify-prefs` and
`GET/PUT/DELETE /api/im/notify-prefs/repos/{repo_key}`) are not yet exposed
through the `grape` CLI (`grape-dev/grape-cli` is a separate repository).
Adding `grape im notify-prefs ...` commands that consume this PR's OpenAPI
contract is tracked as a cross-repo follow-up for maintainer confirmation.

## MySQL migration real-database run

`tests/runtime/im/test_notify_prefs.py` verifies migration `013_notify_preferences.py`
idempotence on SQLite and asserts the MySQL translation path through
`translate_sql` strings. Running the migration against a real MySQL instance is
deferred to the deployment verification environment (no MySQL service is
available in the unit-test sandbox).
