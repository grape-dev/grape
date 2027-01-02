# Makefile — Grape unified build entry point
#
# Usage:
#   make help    - show available targets
#   make install - install package in editable mode (core deps)
#   make install-dev - install with dev dependencies
#   make test    - run pytest test suite
#   make deploy-preflight - verify gateway /api/runtime upstream ownership (Issue #3764)
#   make run     - start the API server (dev mode, port 3000)
#   make sync-skills - sync official skills from grape-skills repo
#   make lint    - run basic import/syntax checks
#   make clean   - remove build artifacts and caches
#   make docker  - build and run via docker-compose (from deploy/)

PYTHON ?= $(shell if [ -x venv/bin/python ]; then echo venv/bin/python; elif [ -x .venv/bin/python ]; then echo .venv/bin/python; else echo python3; fi)
PORT ?= 3000
VENV ?= .venv
TEST_PYTHON ?= $(PYTHON)
# 逐域测试的领域顺序（可覆盖：make test-domains DOMAINS="kernel api"）
DOMAINS ?= arch contracts kernel insight api mgmt runtime
GATE_ARGS ?=

.PHONY: help install install-dev install-all test test-fast run sync-skills lint clean docker deploy-preflight test-domains test-js test-runtime-baseline test-incremental install-worker agent-identity-inventory agent-identity-repair agent-identity-blocked

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Install package in editable mode (core deps only)
	$(PYTHON) -m pip install -e .

install-dev: ## Install with dev dependencies (pytest, playwright, etc.)
	$(PYTHON) -m pip install -e ".[dev]"

install-all: ## Install with all optional dependencies (mysql, obs, im)
	$(PYTHON) -m pip install -e ".[all]"

install-worker: ## Install worker-only dependencies
	$(PYTHON) -m pip install -e ".[worker]"

.PHONY: gate-env
gate-env: ## Probe gate toolchain + repo import chain; exit 3 when the machine cannot run the gates (Issue #5417)
	@$(PYTHON) scripts/check_gate_env.py

test: gate-env ## Run pytest test suite
	$(PYTHON) -m pytest tests/ -v

deploy-preflight: ## Verify gateway /api/runtime* upstream ownership (Issue #3764)
	@for f in deploy/nginx-grape-cluster.conf deploy/nginx-grape-four-process.conf deploy/nginx-grape-compose.conf; do \
		echo "== $$f"; \
		$(PYTHON) scripts/verify_nginx_upstream.py --nginx-conf "$$f" || exit 1; \
	done
	@echo "== deploy/nginx-grape.conf (deprecated 3-process layout)"
	@$(PYTHON) scripts/verify_nginx_upstream.py --nginx-conf deploy/nginx-grape.conf \
		--ports mgmt=38080,event=38081,worker=38082,insight=38083
	@$(PYTHON) scripts/verify_nginx_upstream.py \
		$(if $(NGINX_CONF),--nginx-conf "$(NGINX_CONF)",)

test-domains: ## Run tests per domain in isolated processes (stable order; see tests/README.md)
	@rc=0; for d in $(DOMAINS); do \
		echo "== tests/$$d =="; \
		$(TEST_PYTHON) -m pytest tests/$$d -q --continue-on-collection-errors || rc=1; \
	done; exit $$rc

test-js: ## Run the node test suite (tests/js/**, tests/api/js/**)
	@rc=0; n=0; for f in tests/js/test_*.js tests/api/js/test_*.js; do \
		[ -f "$$f" ] || continue; \
		echo "== $$f"; n=$$((n + 1)); \
		node "$$f" >/dev/null || { rc=1; echo "FAILED: $$f"; }; \
	done; \
	if [ "$$n" -eq 0 ]; then \
		echo "test-js: 未匹配到任何 JS 用例（glob 失配，禁止静默通过）" >&2; \
		exit 1; \
	fi; \
	exit $$rc

test-fast: ## Run pytest (fast: skip slow/e2e markers)
	$(PYTHON) -m pytest tests/ -v -m "not e2e_ui and not atomic"

test-runtime-baseline: ## tests/runtime 基线已知失败（quarantine）判定：只对新增/滞留条目判红（Issue #5177）
	$(TEST_PYTHON) scripts/run_runtime_tests.py tests/runtime
test-incremental: ## Run PR incremental gate (Issue #6882): guards always run + mapped business domains
	@if [ -z "$(GATE_BASE)" ] || [ "$(GATE_BASE)" = "HEAD" ]; then \
		echo "test-incremental: 必须显式传 GATE_BASE=origin/<合入分支>（默认/HEAD 会造成空 diff 静默通过，D6② 禁止）" >&2; \
		exit 2; \
	fi
	$(TEST_PYTHON) scripts/pr_incremental_gate.py --base "$(GATE_BASE)" --head HEAD $(GATE_ARGS)

run: ## Start the API server (dev mode)
	$(PYTHON) quickstart.py --native --foreground

sync-skills: ## Sync official skills from grape-skills repo
	bash scripts/sync_skills.sh

# duplicate-defs 同时扫 src/ 与 tests/：pytest 按「模块级函数名」收集用例，同名时后者
# 覆盖前者，被覆盖的用例既不收集也不报错——等于一条用例静默消失。默认参数只扫 src，
# 所以 tests/ 一直是空白区（扫一遍约 4s）。
lint: gate-env ## Basic import/syntax check + undefined-name ratchet (F821) + duplicate-defs gate + F811 ratchet + async-blocking + db_lock external-IO ratchets + descriptor/manifest drift
	@set -e; LINT_PYTHON="$$(bash scripts/grape-python.sh)"; \
	"$$LINT_PYTHON" -c "import src.api.main; print('import OK')"; \
	"$$LINT_PYTHON" scripts/check_import_boundaries.py; \
	"$$LINT_PYTHON" scripts/check_undefined_names.py; \
	"$$LINT_PYTHON" scripts/check_duplicate_defs.py; \
	"$$LINT_PYTHON" scripts/check_duplicate_defs.py tests; \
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
		tests/api/test_issue_8216_skills_detail_name_repo_scope.py \
		tests/scripts/test_check_change_size.py \
		tests/scripts/test_check_read_path_lock.py \
		tests/scripts/test_check_metric_collectable.py \
		tests/scripts/test_check_secrets_sql_literals.py \
		tests/scripts/test_check_import_boundaries.py \
		tests/scripts/test_check_comment_hygiene.py \
		tests/runtime/test_issue_8289_browser_cache_fallback.py \
		tests/runtime/test_issue_7358_native_arch_preflight.py \
		tests/runtime/test_issue_5176_workspace_cache.py \
		tests/runtime/test_issue_8280_branch_guard_pr_query_resilience.py \
		tests/runtime/test_issue_8330_engine_crash_diagnostics.py \
		tests/runtime/test_issue_5206_guard_rollup_r1_fixes.py

clean: ## Remove build artifacts and caches
	rm -rf build/ dist/ *.egg-info src/*.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true

docker: ## Build and run via docker-compose (from deploy/)
	docker compose -f deploy/docker-compose.yml up --build

agent-identity-inventory: ## Inventory path B repos needing bot identity (PROVIDER=gitcode)
	$(PYTHON) scripts/agent_identity_repair.py inventory --provider $(or $(PROVIDER),gitcode)

agent-identity-repair: ## Repair path B repo bot identity; dry-run by default (EXECUTE=1 ACTOR=<user_id>)
	$(PYTHON) scripts/agent_identity_repair.py repair --provider $(or $(PROVIDER),gitcode) $(if $(filter 1,$(EXECUTE)),--execute --actor-user-id $(ACTOR))

agent-identity-blocked: ## List blocked path B repos (PROVIDER=gitcode)
	$(PYTHON) scripts/agent_identity_repair.py blocked --provider $(or $(PROVIDER),gitcode)
