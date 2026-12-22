# End-to-End Tests

This directory holds containerized end-to-end suites for Grape features. Each suite is a self-contained subdirectory with its own compose project, runner, fixtures, mocks, and README. Suites exercise real application containers and real dependencies such as MySQL and the storage backend; only external systems that cannot run locally (Git hosting APIs and LLM endpoints) are replaced by local mocks.

## Suites

- [grape-context](grape-context/README.md): configures a target, triggers issues through the webhook and admin refresh paths, evaluates and generates context, publishes through a pull request merge, and consolidates the aggregate view.

## Adding a suite

Create `e2e-tests/<suite>/` with a short README that states what the suite proves and how to run it. Keep the suite isolated: use its own compose project name, named volumes, loopback ports, and a `.work/` directory for generated certificates, env files, and results (ignored by git). Build images from the working tree with a suite-specific tag so running `grape-dev` containers and `:latest` images are not touched. Mock only external services, assert on API responses, database rows, and artifacts read back from storage, start from a clean database volume, and leave a way to inspect diagnostics on failure. Pass `--keep` where supported to inspect the stack after a run.
