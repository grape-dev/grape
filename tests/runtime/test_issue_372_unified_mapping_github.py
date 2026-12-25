import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


def _grep_source(filepath, pattern):
    with open(os.path.join(ROOT, filepath), encoding="utf-8") as f:
        return pattern in f.read()


def _module_source(module_name):
    import importlib
    import inspect

    return inspect.getsourcefile(importlib.import_module(module_name))


def test_issues_center_get_user_id_uses_provider_split():
    assert _grep_source("src/domains/runtime/issues_center.py", "um_column_for_repo")


def test_issues_center_get_feishu_open_id_uses_provider_split():
    assert _grep_source("src/domains/runtime/issues_center.py", "um_column_for_repo")


def test_session_store_set_issue_stage_uses_provider_split():
    assert _grep_source("src/api/session_store.py", "um_column_for_repo")


def test_pipeline_resolve_feishu_name_uses_provider_split():
    assert _grep_source("src/domains/runtime/routes/pipeline.py", "um_column_for_repo")


def test_session_manager_get_feishu_open_id_has_github_fallback():
    source = _module_source("src.kernel.session_manager")
    assert _grep_source(source, "github_login")
    assert _grep_source(source, "FR-20.8")


def test_session_manager_update_uses_insert_ignore_not_replace():
    with open(_module_source("src.kernel.session_manager"), encoding="utf-8") as f:
        content = f.read()
    idx = content.find("def update_unified_user_info")
    assert idx > 0, "update_unified_user_info function not found"
    next_def = content.find("\ndef ", idx + 1)
    if next_def < 0:
        next_def = idx + 3000
    body = content[idx:next_def]
    assert "INSERT OR IGNORE" in body, (
        "update_unified_user_info should use INSERT OR IGNORE"
    )
    assert "INSERT OR REPLACE INTO unified_user_mapping" not in body, (
        "update_unified_user_info should NOT use INSERT OR REPLACE for unified_user_mapping"
    )


def test_prompt_builder_uses_insert_ignore_not_replace():
    with open(_module_source("src.kernel.prompt_builder"), encoding="utf-8") as f:
        content = f.read()
    idx = content.find("Save User Mapping")
    assert idx > 0, "Save User Mapping section not found"
    section = content[idx:idx + 500]
    assert "INSERT OR IGNORE" in section, (
        "prompt_builder agent instruction should use INSERT OR IGNORE"
    )
    assert "INSERT OR REPLACE" not in section, (
        "prompt_builder should NOT instruct agent to use INSERT OR REPLACE"
    )


def test_chat_update_uses_gitcode_user_column():
    assert _grep_source("src/domains/runtime/routes/chat.py", "gitcode_user=?")


def test_get_feishu_open_id_fallback_on_empty_open_id():
    import inspect
    from src.kernel.session_manager import get_feishu_open_id
    src = inspect.getsource(get_feishu_open_id)
    assert "not row or not row[0]" in src, (
        "get_feishu_open_id 回退条件必须是 'not row or not row[0]'，"
        "否则 gitcode_user 撞名命中无飞书行时不回退 github_login → 通知回归"
    )
