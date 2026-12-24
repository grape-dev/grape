from __future__ import annotations

import os
from pathlib import Path

import src.kernel.help_page_gen as gen

REPO_ROOT = Path(os.path.dirname(os.path.abspath(__file__))).parent.parent
HELP_HTML = REPO_ROOT / "src" / "api" / "frontend" / "shell" / "help.html"
STATIC_OPENAPI = REPO_ROOT / "src" / "api" / "frontend" / "shell" / "openapi.json"


def test_generate_default_target_is_controlled_path():
    assert gen.OUT_PATH == HELP_HTML


def test_generate_to_injected_path_does_not_touch_committed_help_html(tmp_path):
    before = HELP_HTML.read_bytes()
    out = tmp_path / "help.html"
    n = gen.generate(out_path=out)
    assert n > 0
    assert out.exists()
    assert out.read_text(encoding="utf-8") == gen.build_help_html(gen.build_data())
    assert HELP_HTML.read_bytes() == before, "受控 help.html 被测试期生成污染"


def test_test_env_detection_disables_startup_refresh():
    assert gen.running_in_test() is True
    assert gen.should_refresh_on_startup() is False


def test_write_openapi_contract_injected_paths_leave_committed_static_untouched(tmp_path):
    from src.kernel.help_page_gen import write_openapi_contract

    before = STATIC_OPENAPI.read_bytes() if STATIC_OPENAPI.exists() else None
    help_copy = tmp_path / "help-api-openapi.json"
    static_copy = tmp_path / "static-openapi.json"
    schema = {"openapi": "3.1.0", "paths": {"/api/ping": {"get": {"operationId": "ping"}}}}

    written = write_openapi_contract(schema, help_path=help_copy, static_path=static_copy)

    assert written == 1
    assert help_copy.exists() and static_copy.exists()
    if before is not None:
        assert STATIC_OPENAPI.read_bytes() == before, "受跟踪 openapi.json 被污染"


def test_startup_refresh_is_guarded_in_source():
    server_tasks = (REPO_ROOT / "src" / "api" / "server_tasks.py").read_text(encoding="utf-8")
    grape_server = (REPO_ROOT / "src" / "api" / "grape_server.py").read_text(encoding="utf-8")
    assert "should_refresh_on_startup" in server_tasks
    assert "should_refresh_on_startup" in grape_server
