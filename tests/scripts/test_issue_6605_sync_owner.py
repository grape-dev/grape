"""Issue #6605 — sync_domain_views 的 per-table owner 与视图登记配置。

契约（对应 docs/issue-6605/plan.md S4）：
  1. ``owner_db_for``：非默认域归属的表按 ``configs/table_ownership.json`` 推导
     owner 库名（dev 族 / prod 族），未知命名族回落默认 owner 库；
  2. 默认同步清单包含 ``grape_t_plugin_registry`` 与 ``grape_t_repo_credentials``；
  3. 视图补建白名单（scripts/view_create_missing_allowlist.txt）登记
     ``grape_t_plugin_registry``；
  4. table_ownership.json：rc owner=insight 的跨域视图应在 mgmt/runtime（原
     ``["insight","mgmt"]`` 把 owner 库登记成视图持有方，与归属不一致）。
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import sync_domain_views as sdv  # noqa: E402

_REPO_ROOT = ROOT


def test_owner_db_for_resolves_domain_owner():
    """归属唯一权威是 table_ownership.json：plugin_registry→mgmt、rc→insight。"""
    assert sdv.owner_db_for("grape_t_plugin_registry", "grape_runtime_db") == "grape_mgmt_db"
    assert sdv.owner_db_for("grape_t_repo_credentials", "grape_runtime_db") == "grape_insight_db"
    # dev 库族同名推导
    assert sdv.owner_db_for("grape_t_plugin_registry", "grape_dev_runtime") == "grape_dev_mgmt"
    assert sdv.owner_db_for("grape_t_repo_credentials", "grape_dev_runtime") == "grape_dev_insight"


def test_owner_db_for_unknown_table_keeps_default():
    """未登记表/未知命名族 → 保持默认 owner 库（旧行为不变）。"""
    assert sdv.owner_db_for("agent_tasks", "grape_runtime_db") == "grape_runtime_db"
    assert sdv.owner_db_for("grape_t_plugin_registry", "custom_db") == "custom_db"


def test_default_sync_tables_cover_contract_tables():
    assert "grape_t_plugin_registry" in sdv.DEFAULT_SYNC_TABLES
    assert "grape_t_repo_credentials" in sdv.DEFAULT_SYNC_TABLES


def test_view_create_allowlist_covers_contract_tables():
    path = os.path.join(_REPO_ROOT, "scripts", "view_create_missing_allowlist.txt")
    with open(path, encoding="utf-8") as f:
        entries = {ln.split("#", 1)[0].strip() for ln in f if ln.strip()}
    assert "grape_t_plugin_registry" in entries
    assert "grape_t_repo_credentials" in entries


def test_table_ownership_rc_views_non_owner_only():
    path = os.path.join(_REPO_ROOT, "configs", "table_ownership.json")
    data = json.load(open(path, encoding="utf-8"))
    assert data["tables"]["grape_t_repo_credentials"] == "insight"
    assert data["views"]["grape_t_repo_credentials"] == ["mgmt", "runtime"]
    assert data["tables"]["grape_t_plugin_registry"] == "mgmt"
    assert set(data["views"].get("grape_t_plugin_registry") or []) == {"insight", "runtime"}
