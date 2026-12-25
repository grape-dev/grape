import ast
import os
import sys
from collections import Counter

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

_DB_SETUP = os.path.join(ROOT, "src", "api", "db_setup.py")

BASELINE_VERSIONS = {
    "202611020001": "create-patrol-findings-table",
    "202611020002": "rebuild-patrol-findings-unique-with-issue-id",
    "202611020004": "issue627_drop_legacy_production_release",
    "202611030001": "issue658_agent_runtimes_role_tags",
    "202611030003": "perf_obs_llm_usage_engine_index",
    "202611040001": "issue979_scene_nodes_skill_id_backfill",
    "202611040002": "perf_issue_repo_created_index",
    "202611040003": "perf_issue_status_priority_index",
    "202611060001": "create-branch-guard-state-table",
    "202611060002": "add-branch-guard-pending-columns",
    "202611060003": "backfill_events_terminal_completed_at",
    "202611060004": "issue995_issue_vcs_exists_columns",
    "202611070001": "issue865_agent_runtimes_model",
    "202611080002": "issue1496_normalize_legacy_health_column",
    "202611080003": "issue1495_task_messages_created_at_default",
    "202611080004": "task-liveness-revived-at",
    "202611100002": "create-merge-gate-log-table",
    "202611100003": "scene-pin-columns",
    "202611120001": "backfill_events_terminal_completed_at_1497",
    "202611120002": "add-autopilot-exec-agent-task-id",
    "202611120003": "uuid-pk-grape-accounts-and-user-id-cols",
    "202611120004": "add-agent-tasks-trace-context",
    "202611130001": "repair-autopilot-exec-agent-task-id",
    "202611140001": "create-credential-usage-log-table",
    "202611140002": "create-system-credentials-table",
    "202611140003": "repair-agent-tasks-trace-context",
    "202611140004": "issue-state-scene-user-id-text-normalize",
    "202611150001": "seed-agent-types-from-config",
    "202611150002": "seed-event-action-filter-defaults",
}

_ADJUDICATED_SHARED = {
    "202611020001", "202611020002", "202611020004",
    "202611030001", "202611030003",
    "202611040001", "202611040002", "202611040003",
    "202611060001", "202611060002", "202611060003", "202611060004",
    "202611070001",
    "202611080002", "202611080003", "202611080004",
    "202611100002", "202611100003",
    "202611120001", "202611120002", "202611120003", "202611120004",
    "202611130001",
    "202611140001", "202611140002", "202611140003", "202611140004",
    "202611150001", "202611150002",
}

_RETIRED_OLD_NUMBERS = (
    "202611080001", "202611090001", "202611090002", "202611100001",
)

_FN_DOUBLE_REGISTER_ALLOWED: set = set()


def _registered_migrations():
    with open(_DB_SETUP, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    out = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "register_migration"):
            continue
        kw = {}
        for kwarg in node.keywords:
            if kwarg.arg in ("version", "name"):
                try:
                    kw[kwarg.arg] = ast.literal_eval(kwarg.value)
                except (ValueError, SyntaxError):
                    kw[kwarg.arg] = None
            elif kwarg.arg == "fn":
                if isinstance(kwarg.value, ast.Name):
                    kw["fn"] = kwarg.value.id
        out.append((kw.get("version"), kw.get("name"), kw.get("fn")))
    return out


def test_migration_no_baseline_version_collision():
    ours = {v: n for v, n, _ in _registered_migrations() if v}
    collisions = []
    for ver, base_name in BASELINE_VERSIONS.items():
        if ver in ours and ours[ver] != base_name:
            collisions.append(
                f"{ver}: ours={ours[ver]!r} vs baseline={base_name!r}")
    assert not collisions, (
        "与基线同号异名的迁移（撞号回归，基线已盖章库会按号跳过"
        "本链 fn）：\n" + "\n".join(collisions) +
        "\n请改号到本链独立号段（参照 G4：202611120001-4 / 202611150005-6），"
        "并保证改号迁移幂等。")
    for ver in _RETIRED_OLD_NUMBERS:
        assert ver not in ours, (
            f"历史撞号旧号 {ver} 不应再注册（已改号到独立号段）")
    shared = set(ours) & set(BASELINE_VERSIONS)
    unadjudicated = shared - _ADJUDICATED_SHARED
    assert not unadjudicated, (
        f"与基线交集出现未裁定项 {sorted(unadjudicated)}——"
        "新增共享迁移必须先经撞号裁定（同名继承或改号）")


def test_migration_chain_reconciliation():
    regs = [r for r in _registered_migrations() if r[0] is not None]
    assert regs, "注册链为空——AST 解析失败？"
    versions = [v for v, _, _ in regs]
    dup_versions = [v for v, c in Counter(versions).items() if c > 1]
    assert not dup_versions, f"版本号重复注册（盖章竞态）：{dup_versions}"
    fns = [fn for _, _, fn in regs if fn]
    for fn, cnt in Counter(fns).items():
        if cnt > 1:
            assert fn in _FN_DOUBLE_REGISTER_ALLOWED, (
                f"fn {fn} 注册了 {cnt} 次——每个迁移 fn 恰好一次注册"
                "（新意图请写独立 fn）")
