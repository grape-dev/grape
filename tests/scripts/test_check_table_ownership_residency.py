"""清单 ↔ information_schema 比对脚本（scripts/check_table_ownership_residency.py）单测。

两层 seam：
1. 纯函数 `classify` / `exempt_reasons`：清单登记的表在某个域库里如何归类
   （实存 / 外部写入方豁免 / 未归类缺失），不连库；
2. `check` + `exit_code`：缺 DSN 时「不适用」放行、连库失败判无法校验、
   未归类缺失非 0 退出——用假的 dsn_lookup / fetch_present 驱动，不依赖真库。

脚本的意义是把 #7250 的验收从「看日志」变成可执行断言，所以判定口径（哪些缺席算豁免、
哪些必须报）必须有测试锁住，否则脚本自己就会悄悄放过真缺表。
"""
import importlib.util
import pathlib
import sys

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "check_table_ownership_residency.py"

spec = importlib.util.spec_from_file_location("check_table_ownership_residency", SCRIPT)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["check_table_ownership_residency"] = mod
spec.loader.exec_module(mod)

_MANIFEST = {
    "tables": {
        "admin_users": "mgmt",
        "admin_ai_chat_message": "mgmt",
        "grape_t_guard_check": "insight",
        "agent_tasks": "runtime",
    },
    "_residency_sample_exclude": {"tables": ["admin_ai_chat_message", "grape_t_guard_check"]},
    "_not_in_current_schema": {"tables": {"template_usage": "mgmt"}},
    "_per_domain_tables": {"tables": ["grape_t_schema_migrations"]},
}


def test_classify_splits_present_exempt_and_missing():
    out = mod.classify(_MANIFEST["tables"], "mgmt",
                       present={"admin_users"}, exempt=mod.exempt_reasons(_MANIFEST))
    assert out["present"] == ["admin_users"]
    assert [n for n, _ in out["exempt"]] == ["admin_ai_chat_message"]
    assert out["missing"] == []


def test_classify_reports_unclassified_missing():
    out = mod.classify(_MANIFEST["tables"], "mgmt", present=set(), exempt=mod.exempt_reasons(_MANIFEST))
    assert out["missing"] == ["admin_users"], "没有任何豁免声明的缺席必须报出来"


def test_exempt_reasons_cover_all_three_declarations():
    reasons = mod.exempt_reasons(_MANIFEST)
    assert "_residency_sample_exclude" in reasons["admin_ai_chat_message"]
    assert "_residency_sample_exclude" in reasons["grape_t_guard_check"]
    assert "_not_in_current_schema" in reasons["template_usage"]
    assert "_per_domain_tables" in reasons["grape_t_schema_migrations"]


def test_no_dsn_is_not_applicable_and_exits_zero():
    report = mod.check(_MANIFEST, ["mgmt", "runtime", "insight"],
                       dsn_lookup=lambda dom: "", fetch_present=lambda dsn, db: set())
    assert report["applicable"] is False
    assert mod.exit_code(report) == 0


def test_unclassified_missing_exits_one():
    report = mod.check(_MANIFEST, ["mgmt"],
                       dsn_lookup=lambda dom: "mysql://u:p@h:3306/grape_test_mgmt",
                       fetch_present=lambda dsn, db: {"admin_ai_chat_message"})
    assert report["applicable"] is True
    assert report["domains"]["mgmt"]["missing"] == ["admin_users"]
    assert mod.exit_code(report) == 1


def test_connect_failure_is_cannot_verify_not_a_pass():
    def boom(dsn, db):
        raise RuntimeError("Access denied")

    report = mod.check(_MANIFEST, ["mgmt"],
                       dsn_lookup=lambda dom: "mysql://u:p@h:3306/grape_test_mgmt",
                       fetch_present=boom)
    assert report["errors"], "连不上库不得当成「没有未归类缺失」"
    assert mod.exit_code(report) == 2


def test_all_accounted_for_exits_zero():
    report = mod.check(_MANIFEST, ["mgmt"],
                       dsn_lookup=lambda dom: "mysql://u:p@h:3306/grape_test_mgmt",
                       fetch_present=lambda dsn, db: {"admin_users", "admin_ai_chat_message"})
    assert mod.exit_code(report) == 0


def test_repo_manifest_exempts_the_issue_tables():
    """仓库里的真实清单：#7250 全部缺席表（原 4 张 + QA 复审轮同源 admin 家族）都必须是「豁免」。"""
    manifest = mod.load_manifest(SCRIPT.parents[1] / "configs" / "table_ownership.json")
    reasons = mod.exempt_reasons(manifest)
    for name in ("grape_t_guard_check", "grape_t_guard_finding",
                 "admin_ai_chat_message", "admin_agent_alert",
                 "admin_ai_chat_session", "admin_ai_history", "admin_ai_template",
                 "admin_audit_log", "admin_users", "admin_roles",
                 "admin_permission_menus", "admin_role_menu_rel"):
        assert name in reasons, f"{name} 缺席会被报成未归类缺失（清单漏登记豁免）"


def test_domains_come_from_table_ownership_single_source():
    """QA Standards：脚本域集合单一来源 = src/kernel/table_ownership._VALID_DOMAINS（不再双处维护）。"""
    assert mod.DOMAINS == ("mgmt", "runtime", "insight")