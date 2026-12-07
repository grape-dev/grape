"""Issue #5179 回归：测试/启动链不得把生成物写回受跟踪的受控路径。

背景：coding/qa worktree 内运行 `make lint` / 任意 `pytest` 后，受版本控制的
`src/api/frontend/shell/help.html`、`src/api/frontend/shell/openapi.json` 会被
测试期重新生成而出现 `M`（历史同根因 #3747/#3780 关闭后复发）。

守卫面：
- `generate(out_path=...)` 可把输出重定向到临时目录，且不碰受控路径；
- `running_in_test()/should_refresh_on_startup()` 让启动链在 pytest 期跳过刷新；
- `write_openapi_contract(help_path=..., static_path=...)` 可注入落盘目标；
- 启动链源码确实以 `should_refresh_on_startup()` 包住刷新逻辑。
"""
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