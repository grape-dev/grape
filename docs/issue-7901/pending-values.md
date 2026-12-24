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
