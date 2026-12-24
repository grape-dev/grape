
PYTHON ?= $(shell [ -x venv/bin/python ] && echo venv/bin/python || echo python3)
PORT ?= 3000
VENV ?= .venv
TEST_PYTHON ?= $(firstword $(wildcard venv/bin/python .venv/bin/python) $(PYTHON))
DOMAINS ?= arch contracts kernel insight api mgmt runtime

.PHONY: help install install-dev install-all test test-fast run sync-skills lint clean docker deploy-preflight test-domains test-js test-runtime-baseline

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install:
	$(PYTHON) -m pip install -e .

install-dev:
	$(PYTHON) -m pip install -e ".[dev]"

install-all:
	$(PYTHON) -m pip install -e ".[all]"

install-worker:
	$(PYTHON) -m pip install -e ".[worker]"

test:
	$(PYTHON) -m pytest tests/ -v

deploy-preflight:
	@for f in deploy/nginx-grape-cluster.conf deploy/nginx-grape-four-process.conf deploy/nginx-grape-compose.conf; do \
		echo "== $$f"; \
		$(PYTHON) scripts/verify_nginx_upstream.py --nginx-conf "$$f" || exit 1; \
	done
	@echo "== deploy/nginx-grape.conf (deprecated 3-process layout)"
	@$(PYTHON) scripts/verify_nginx_upstream.py --nginx-conf deploy/nginx-grape.conf \
		--ports mgmt=38080,event=38081,worker=38082,insight=38083
	@$(PYTHON) scripts/verify_nginx_upstream.py \
		$(if $(NGINX_CONF),--nginx-conf "$(NGINX_CONF)",)

test-domains:
	@rc=0; for d in $(DOMAINS); do \
		echo "== tests/$$d =="; \
		$(TEST_PYTHON) -m pytest tests/$$d -q --continue-on-collection-errors || rc=1; \
	done; exit $$rc

test-js:
	@rc=0; for f in tests/js/test_*.js; do \
		echo "== $$f"; node "$$f" >/dev/null || { rc=1; echo "FAILED: $$f"; }; \
	done; exit $$rc

test-fast:
	$(PYTHON) -m pytest tests/ -v -m "not e2e_ui and not atomic"

test-runtime-baseline:
	$(TEST_PYTHON) scripts/run_runtime_tests.py tests/runtime

run:
	$(PYTHON) quickstart.py --native --foreground

sync-skills:
	bash scripts/sync_skills.sh

lint:
	@set -e; LINT_PYTHON="$$(bash scripts/grape-python.sh)"; \
	"$$LINT_PYTHON" -c "import src.api.main; print('import OK')"; \
	"$$LINT_PYTHON" scripts/check_import_boundaries.py; \
	"$$LINT_PYTHON" scripts/check_undefined_names.py; \
	"$$LINT_PYTHON" scripts/check_duplicate_defs.py; \
	"$$LINT_PYTHON" scripts/check_f811.py; \
	"$$LINT_PYTHON" scripts/check_async_blocking.py; \
	"$$LINT_PYTHON" scripts/check_db_lock_external_io.py; \
	"$$LINT_PYTHON" scripts/check_lock_heavy_ops.py; \
	"$$LINT_PYTHON" scripts/check_read_path_lock.py; \
	"$$LINT_PYTHON" scripts/check_pipeline_contract.py; \
	"$$LINT_PYTHON" scripts/check_im_seen_dedup.py; \
	"$$LINT_PYTHON" scripts/engine_descriptor_drift.py; \
	"$$LINT_PYTHON" scripts/sandbox_manifest_drift.py; \
	"$$LINT_PYTHON" scripts/check_frontend_syntax_target.py; \
	"$$LINT_PYTHON" scripts/check_change_size.py --warn; \
	"$$LINT_PYTHON" scripts/check_metric_collectable.py --warn; \
	"$$LINT_PYTHON" scripts/check-secrets.py; \
	"$$LINT_PYTHON" scripts/check_comment_hygiene.py; \
	"$$LINT_PYTHON" -m pytest -q tests/mgmt/test_no_binary_platform_dispatch.py \
		tests/mgmt/test_provider_neutral_callsites.py \
		tests/mgmt/test_webhook_single_source.py \
		tests/mgmt/test_vcs_capabilities_probe.py \
		tests/mgmt/test_issue6776_skill_overview_regeneration.py \
		tests/scripts/test_check_change_size.py \
		tests/scripts/test_check_read_path_lock.py \
		tests/scripts/test_check_metric_collectable.py \
		tests/scripts/test_check_secrets_sql_literals.py \
		tests/scripts/test_check_import_boundaries.py \
		tests/scripts/test_check_comment_hygiene.py

clean:
	rm -rf build/ dist/ *.egg-info src/*.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true

docker:
	docker compose -f deploy/docker-compose.yml up --build
