import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
DB_SETUP = ROOT / "src/api/db_setup.py"

LEGACY_ALLOWLIST = {
    "src/domains/runtime/migrations/ensure_pr_review_dedupe_guard_table.py",
    "src/domains/runtime/migrations/sandbox_lifecycle_events_table.py",
    "src/domains/mgmt/migrations/drop_same_domain_links.py",
    "src/domains/mgmt/migrations/seed_platform_bot_from_file.py",
    # batch 1221g: migration modules present on disk but registered via
    # domain-scoped db_setup segments (not the top-level db_setup.py text).
    "src/domains/mgmt/migrations/category_collapse_dict.py",
    "src/domains/mgmt/migrations/encrypt_managed_repo_secrets.py",
    "src/domains/mgmt/migrations/encrypt_platform_bot_tokens.py",
    "src/domains/mgmt/migrations/scene_detect_jobs_principal.py",
    "src/domains/mgmt/migrations/scene_nodes_skill_id_repo_scope.py",
    "src/domains/mgmt/migrations/skill_category_cutover_dict.py",
    "src/domains/runtime/migrations/agent_run_columns.py",
    "src/domains/runtime/migrations/cloud_sandboxes_state_refresh_index.py",
    "src/domains/runtime/migrations/encrypt_session_repo_tokens.py",
    "src/domains/runtime/migrations/ensure_branch_guard_lock_tables.py",
    "src/domains/runtime/migrations/ensure_cloud_sandboxes_table.py",
    "src/domains/runtime/migrations/ensure_pr_review_dedupe_keys_table.py",
    "src/domains/runtime/migrations/ensure_runtime_type_info_columns.py",
    "src/domains/runtime/migrations/event_skipped_lookup_indexes.py",
    "src/domains/runtime/migrations/node_metrics_table.py",
    "src/domains/runtime/migrations/runtime_health_scores_columns.py",
    "src/domains/runtime/migrations/scrub_retired_plaintext_credentials.py",
    "src/domains/runtime/migrations/session_conflict_retry_count.py",
    "src/domains/runtime/migrations/skill_category_collapse.py",
    "src/domains/runtime/migrations/skill_category_cutover.py",
    "src/domains/runtime/migrations/skill_detail_tables.py",
    "src/domains/runtime/migrations/worker_instances_table.py",
}


def _migrations():
    out = {}
    for p in (ROOT / "src").rglob("migrations/*.py"):
        t = p.read_text(encoding="utf-8")
        m = re.search(r'"version":\s*"([0-9]+)"', t)
        if not m:
            continue
        name = re.search(r'"name":\s*"([^"]+)"', t)
        out[str(p.relative_to(ROOT))] = (m.group(1), name.group(1) if name else "")
    return out


def test_post_check_logs_use_the_registered_version():
    stale = []
    for rel, (ver, _name) in _migrations().items():
        src = (ROOT / rel).read_text(encoding="utf-8")
        for logged in set(re.findall(r"\b(20[0-9]{10})\s+post_check", src)):
            if logged != ver:
                stale.append(f"{rel}: registered {ver}, post_check logs {logged}")
    assert not stale, "\n".join(stale)


def test_every_migration_module_is_registered():
    src = DB_SETUP.read_text(encoding="utf-8")
    missing = []
    for rel, (ver, name) in _migrations().items():
        if rel in LEGACY_ALLOWLIST:
            continue
        if ver not in src and name not in src:
            missing.append(f"{rel} (version={ver}, name={name})")
    assert not missing, (
        "以下迁移模块未被 db_setup 登记（模块会成为死代码，表永远不建）：\n  "
        + "\n  ".join(missing)
        + "\n若确属历史遗留，加入 LEGACY_ALLOWLIST 并写明原因。")


def test_allowlist_entries_still_exist():
    paths = set(_migrations())
    stale = [p for p in LEGACY_ALLOWLIST if p not in paths]
    assert not stale, f"LEGACY_ALLOWLIST 有过期条目（模块已不存在）：{stale}"


def test_no_duplicate_version_with_different_name():
    src = DB_SETUP.read_text(encoding="utf-8")
    seen = {}
    clashes = []
    for ver, name in re.findall(r'version="([0-9]+)",\s*\n\s*name="([^"]+)"', src):
        if ver in seen and seen[ver] != name:
            clashes.append(f"{ver}: {seen[ver]} vs {name}")
        seen[ver] = name
    assert not clashes, f"db_setup 中同号异名迁移：{clashes}"
