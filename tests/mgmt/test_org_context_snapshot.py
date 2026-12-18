"""组织上下文快照：L0-L3 选取、预算/凭证过滤、DB 只存引用。"""
from __future__ import annotations

import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.mgmt import org_context_snapshot as snap_mod
from src.kernel.config import WORKSPACE_DIR
from src.kernel.session_manager import db, db_lock

ORG = "01998d6a-7b1e-7cc2-9f6c-3f2a1d4e5b70"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


def _cleanup() -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_org_context_snapshot WHERE org_id=?", (ORG,))
        db.commit()
    shutil.rmtree(os.path.join(WORKSPACE_DIR, "context-snapshots", f"org-{ORG}"),
                  ignore_errors=True)


def _files() -> dict[str, str]:
    return {
        "org-context/rules.md": "# 组织硬规则\n\n安全合规",
        "org-context/profile.md": "# 组织简介\n\nN",
        "org-context/architecture.md": "# 架构\n\n跨仓契约",
        "org-context/standards/no-force.md": "# 禁止强推",
        "org-context/repos/gitcode/a/b/context.md": "# 目标仓库上下文",
        "org-context/repos/gitcode/a/c/context.md": "# 其他仓库，不应注入",
        "org-context/knowledge/1-org.md": "# 组织知识",
        "org-context/knowledge/2-secret-token.md": "# token=xxx",
        "org-context/demands/1/brief.md": "# 需求 brief\n\n验收标准",
        "org-context/demands/1/dispatch-plan.md": "# 下派计划",
        "org-context/demands/1/acceptance.md": "# 验收",
    }


def test_snapshot_selects_l0_l1_l2_l3_and_filters_credentials(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 901, "org_issue_number": 1,
                "targets_requested": ["gitcode:a/b"]}

    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)
    assert snap_id
    snap = snap_mod.get_snapshot(snap_id)
    assert snap["org_id"] == ORG
    assert snap["dispatch_id"] == "901"
    assert snap["total_bytes"] > 0
    manifest = snap["manifest"]
    assert "org-context/rules.md" in manifest
    assert "org-context/repos/gitcode/a/b/context.md" in manifest
    assert "org-context/repos/gitcode/a/c/context.md" not in manifest
    assert "org-context/knowledge/2-secret-token.md" not in manifest
    assert "org-context/demands/1/brief.md" in manifest
    # DB manifest 不能内嵌正文
    assert all("content" not in meta for meta in manifest.values())

    loaded, missing = snap_mod.load_snapshot_files(snap_id)
    assert not missing
    assert "安全合规" in loaded["org-context/rules.md"]
    assert "其他仓库" not in "".join(loaded.values())


def test_snapshot_budget_truncates_per_file(monkeypatch):
    huge = {"org-context/rules.md": "# rules\n" + "x" * (70 * 1024),
            "org-context/profile.md": "# profile"}
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: huge)
    snap_id = snap_mod.build_org_snapshot(
        ORG, {"id": 902, "org_issue_number": 1, "targets_requested": []})
    loaded, _missing = snap_mod.load_snapshot_files(snap_id)
    assert len(loaded["org-context/rules.md"].encode("utf-8")) <= 8 * 1024 + 100
    assert "已截断" in loaded["org-context/rules.md"]


def test_dispatch_context_bundle(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 903, "org_issue_number": 1,
                "targets_requested": ["gitcode:a/b"]}
    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)

    from src.domains.mgmt import org_dispatch as od

    monkeypatch.setattr(od, "_get_dispatch_row", lambda c, did: {
        "id": 903, "org_id": ORG, "org_issue_number": 1, "status": "running",
        "plan_json": '{"title": "需求一"}',
    })
    monkeypatch.setattr(od, "_get_target_rows", lambda c, did: [{
        "repo_key": "gitcode:a/b", "child_issue_number": 7,
        "status": "running", "pr_number": 0, "error": "",
    }])
    bundle = snap_mod.build_dispatch_context_bundle(ORG, 903)
    assert bundle["snapshot"]["id"] == snap_id
    assert bundle["org_issue_number"] == 1
    assert "org-context/rules.md" in bundle["files"]
    assert bundle["targets"][0]["repo_key"] == "gitcode:a/b"


def test_bundle_overlays_current_acceptance(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 906, "org_issue_number": 1,
                "targets_requested": ["gitcode:a/b"]}
    snap_mod.build_org_snapshot(ORG, dispatch)
    current = dict(_files())
    current["org-context/demands/1/acceptance.md"] = "# 最新验收\n\n结论"
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: current)

    from src.domains.mgmt import org_dispatch as od

    monkeypatch.setattr(od, "_get_dispatch_row", lambda c, did: {
        "id": 906, "org_id": ORG, "org_issue_number": 1, "status": "needs_review",
        "plan_json": '{"title": "需求一"}',
    })
    monkeypatch.setattr(od, "_get_target_rows", lambda c, did: [])
    bundle = snap_mod.build_dispatch_context_bundle(ORG, 906)
    assert bundle["files"]["org-context/demands/1/acceptance.md"].startswith("# 最新验收")


def test_snapshot_is_idempotent_per_dispatch(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 904, "org_issue_number": 1, "targets_requested": []}
    first = snap_mod.build_org_snapshot(ORG, dispatch)
    second = snap_mod.build_org_snapshot(ORG, dispatch)
    assert first == second
    with db_lock:
        cnt = db.cursor().execute(
            "SELECT COUNT(*) FROM grape_t_org_context_snapshot WHERE org_id=? AND dispatch_id=?",
            (ORG, 904)).fetchone()[0]
    assert cnt == 1


def test_collect_knowledge_files_injects_org_snapshot(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 905, "org_issue_number": 1,
                "targets_requested": ["gitcode:a/b"]}
    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)
    repo_key = "gitcode:ctx/snapshot-consumer"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (repo_key,))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, org_context_snapshot_id) VALUES (?,?,?,?,?, 'active', ?)",
            ("1", "", repo_key, 7, "snapshot consumer", snap_id),
        )
        db.commit()
    try:
        from src.domains.runtime.engine.service import collect_knowledge_files

        collected = collect_knowledge_files(repo_key, "coding", "#7")
        knowledge = collected.get("knowledge") or {}
        assert "org-context/rules.md" in knowledge
        assert "安全合规" in knowledge["org-context/rules.md"]["content"]
        assert "org-context/repos/gitcode/a/c/context.md" not in knowledge
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM issue WHERE repo_key=?", (repo_key,))
            db.commit()


def _patch_dispatch(monkeypatch, dispatch: dict, targets: list[dict]) -> None:
    from src.domains.mgmt import org_dispatch as od

    monkeypatch.setattr(
        od, "_get_dispatch_row",
        lambda c, did: dispatch if str(did) == str(dispatch["id"]) else None)
    monkeypatch.setattr(
        od, "_get_target_rows",
        lambda c, did: targets if str(did) == str(dispatch["id"]) else [])


def _drop_snapshots(*org_ids: str) -> None:
    with db_lock:
        c = db.cursor()
        for org_id in org_ids:
            c.execute("DELETE FROM grape_t_org_context_snapshot WHERE org_id=?", (org_id,))
        db.commit()
    for org_id in org_ids:
        shutil.rmtree(os.path.join(WORKSPACE_DIR, "context-snapshots", f"org-{org_id}"),
                      ignore_errors=True)


def test_dispatch_context_read_visible_to_child_issue_org(monkeypatch):
    """#4352：子 Issue 所属组织（目标仓当前托管组织）可读取批次快照。"""
    child_org = "child-org-4352"
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_id_by_repo_key",
                        lambda repo_key: child_org)
    dispatch = {"id": 907, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    targets = [{"repo_key": "gitcode:a/b", "child_issue_number": 7,
                "status": "running", "pr_number": 0, "error": ""}]
    _patch_dispatch(monkeypatch, dispatch, targets)
    try:
        bundle, status = snap_mod.dispatch_context_read(child_org, 907)
        assert status == 200, (status, bundle)
        assert bundle["org_id"] == child_org
        assert bundle["dispatch_org_id"] == ORG
        assert "org-context/rules.md" in bundle["files"]
    finally:
        _drop_snapshots(ORG, child_org)


def test_dispatch_context_read_distinguishes_403_and_404(monkeypatch):
    """#4352：组织存在但不可见 → 403；dispatch 不存在 → 404，不再混报。"""
    child_org = "child-org-4352-b"
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_id_by_repo_key",
                        lambda repo_key: child_org)
    dispatch = {"id": 908, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    targets = [{"repo_key": "gitcode:a/b", "child_issue_number": 7,
                "status": "running", "pr_number": 0, "error": ""}]
    _patch_dispatch(monkeypatch, dispatch, targets)
    try:
        forbidden, status = snap_mod.dispatch_context_read("foreign-org", 908)
        assert status == 403
        assert forbidden == {}

        missing, status = snap_mod.dispatch_context_read(ORG, "no-such-dispatch")
        assert status == 404
        assert missing == {}
    finally:
        _drop_snapshots(ORG, child_org)


def test_dispatch_context_read_falls_back_when_dispatch_org_unrenderable(monkeypatch):
    """#4352：批次归属组织不可渲染时，回退子 Issue 组织重建快照，仍返回非空内容。"""
    child_org = "child-org-4352-c"

    def _render(org_id):
        return _files() if org_id == child_org else {}

    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files", _render)
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_id_by_repo_key",
                        lambda repo_key: child_org)
    dispatch = {"id": 909, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    targets = [{"repo_key": "gitcode:a/b", "child_issue_number": 7,
                "status": "running", "pr_number": 0, "error": ""}]
    _patch_dispatch(monkeypatch, dispatch, targets)
    try:
        bundle, status = snap_mod.dispatch_context_read(child_org, 909)
        assert status == 200, (status, bundle)
        assert bundle["snapshot_org_id"] == child_org
        assert "org-context/rules.md" in bundle["files"]
    finally:
        _drop_snapshots(ORG, child_org)

# ── Issue #6570：正文落库 + DB 优先 + 显式 missing ──────────────────────────

def _snapshot_files_dir(snap: dict) -> str:
    return os.path.join(WORKSPACE_DIR, snap["storage_path"], "files")


def test_reads_from_db_when_local_files_cleaned(monkeypatch):
    """跨实例读取：本地快照目录不存在时，正文仍从 DB 取回。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 910, "org_issue_number": 1, "targets_requested": ["gitcode:a/b"]}
    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)
    snap = snap_mod.get_snapshot(snap_id)
    shutil.rmtree(_snapshot_files_dir(snap), ignore_errors=True)

    files, missing = snap_mod.load_snapshot_files(snap_id)
    assert not missing
    assert "安全合规" in files["org-context/rules.md"]


def test_local_missing_and_no_db_row_reports_storage_missing(monkeypatch):
    """已声明条目在 DB 与本地都缺失 → missing，不静默丢弃。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 911, "org_issue_number": 1, "targets_requested": ["gitcode:a/b"]}
    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)
    snap = snap_mod.get_snapshot(snap_id)
    os.remove(os.path.join(_snapshot_files_dir(snap), "org-context", "rules.md"))
    with db_lock:
        db.cursor().execute(
            "DELETE FROM grape_t_org_context_snapshot_file "
            "WHERE snapshot_id=? AND rel='org-context/rules.md'", (snap_id,))
        db.commit()

    files, missing = snap_mod.load_snapshot_files(snap_id)
    assert "org-context/rules.md" not in files
    assert missing["org-context/rules.md"]["reason"] == "storage_missing"
    assert "org-context/profile.md" in files


def test_hash_mismatch_marks_missing(monkeypatch):
    """DB 正文与 manifest hash 不一致 → hash_mismatch，不返回被篡改内容。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 912, "org_issue_number": 1, "targets_requested": ["gitcode:a/b"]}
    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)
    snap = snap_mod.get_snapshot(snap_id)
    shutil.rmtree(_snapshot_files_dir(snap), ignore_errors=True)
    with db_lock:
        db.cursor().execute(
            "UPDATE grape_t_org_context_snapshot_file SET content='tampered' "
            "WHERE snapshot_id=? AND rel='org-context/rules.md'", (snap_id,))
        db.commit()

    files, missing = snap_mod.load_snapshot_files(snap_id)
    assert "org-context/rules.md" not in files
    assert missing["org-context/rules.md"]["reason"] == "hash_mismatch"


def test_legacy_snapshot_without_db_rows_and_local_reports_legacy(monkeypatch):
    """历史快照无正文行且本地已清理 → reason=legacy_snapshot。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 913, "org_issue_number": 1, "targets_requested": ["gitcode:a/b"]}
    snap_id = snap_mod.build_org_snapshot(ORG, dispatch)
    snap = snap_mod.get_snapshot(snap_id)
    shutil.rmtree(_snapshot_files_dir(snap), ignore_errors=True)
    with db_lock:
        db.cursor().execute(
            "DELETE FROM grape_t_org_context_snapshot_file WHERE snapshot_id=?",
            (snap_id,))
        db.commit()

    files, missing = snap_mod.load_snapshot_files(snap_id)
    assert not files
    assert missing["org-context/rules.md"]["reason"] == "legacy_snapshot"


def test_bundle_files_meta_covers_manifest_and_degrades_on_rules_missing(monkeypatch):
    """返回体 files_meta 覆盖 manifest，rules.md missing 时 degraded=true + warnings。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    dispatch = {"id": 914, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    targets = [{"repo_key": "gitcode:a/b", "child_issue_number": 7,
                "status": "running", "pr_number": 0, "error": ""}]
    _patch_dispatch(monkeypatch, dispatch, targets)
    snap_id = snap_mod.build_org_snapshot(
        ORG, {"id": 914, "org_issue_number": 1, "targets_requested": ["gitcode:a/b"]})
    snap = snap_mod.get_snapshot(snap_id)
    os.remove(os.path.join(_snapshot_files_dir(snap), "org-context", "rules.md"))
    with db_lock:
        db.cursor().execute(
            "DELETE FROM grape_t_org_context_snapshot_file "
            "WHERE snapshot_id=? AND rel='org-context/rules.md'", (snap_id,))
        db.commit()

    try:
        bundle, status = snap_mod.dispatch_context_read(ORG, 914)
        assert status == 200, (status, bundle)
        manifest = set((bundle["snapshot"].get("manifest") or {}))
        assert manifest <= set(bundle["files_meta"])
        rules = bundle["files_meta"]["org-context/rules.md"]
        assert rules["missing"] is True
        assert rules["reason"] == "storage_missing"
        assert "org-context/rules.md" not in bundle["files"]
        assert bundle["degraded"] is True
        assert bundle["warnings"]
    finally:
        _drop_snapshots(ORG)


def test_empty_manifest_returns_snapshot_missing(monkeypatch):
    """组织无上下文/空 manifest → SNAPSHOT_MISSING，不以空 files 掩盖失败。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: {})
    dispatch = {"id": 915, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    _patch_dispatch(monkeypatch, dispatch, [])
    try:
        bundle, status = snap_mod.dispatch_context_read(ORG, 915)
        assert status == snap_mod.DispatchContextStatus.SNAPSHOT_MISSING
        assert bundle["degraded"] is True
        assert bundle["warnings"]
    finally:
        _drop_snapshots(ORG)


def test_file_read_by_path(monkeypatch):
    """按 dispatch_id + path 读取单文件；未声明 path → NOT_FOUND；越权 → FORBIDDEN。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_id_by_repo_key",
                        lambda repo_key: "")
    dispatch = {"id": 916, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    _patch_dispatch(monkeypatch, dispatch, [])
    snap_mod.build_org_snapshot(
        ORG, {"id": 916, "org_issue_number": 1, "targets_requested": []})
    try:
        entry, status = snap_mod.dispatch_context_file_read(
            ORG, 916, "org-context/rules.md")
        assert status == 200
        assert entry["path"] == "org-context/rules.md"
        assert entry["source"] == "snapshot"
        assert "安全合规" in entry["content"]

        missing, status = snap_mod.dispatch_context_file_read(ORG, 916, "no/such")
        assert status == snap_mod.DispatchContextStatus.NOT_FOUND
        assert missing == {}

        denied, status = snap_mod.dispatch_context_file_read(
            "foreign-org", 916, "org-context/rules.md")
        assert status == snap_mod.DispatchContextStatus.FORBIDDEN
        assert denied == {}
    finally:
        _drop_snapshots(ORG)


def test_file_read_reports_missing_declared_entry(monkeypatch):
    """已声明但 DB/本地都读不到的条目 → missing=true + reason，不以空正文假装成功。"""
    monkeypatch.setattr("src.domains.mgmt.org_context_repo._render_files",
                        lambda org_id: _files())
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_id_by_repo_key",
                        lambda repo_key: "")
    dispatch = {"id": 917, "org_id": ORG, "org_issue_number": 1, "status": "running",
                "plan_json": '{"title": "需求一"}'}
    _patch_dispatch(monkeypatch, dispatch, [])
    snap_id = snap_mod.build_org_snapshot(
        ORG, {"id": 917, "org_issue_number": 1, "targets_requested": []})
    snap = snap_mod.get_snapshot(snap_id)
    os.remove(os.path.join(_snapshot_files_dir(snap), "org-context", "rules.md"))
    with db_lock:
        db.cursor().execute(
            "DELETE FROM grape_t_org_context_snapshot_file "
            "WHERE snapshot_id=? AND rel='org-context/rules.md'", (snap_id,))
        db.commit()
    try:
        entry, status = snap_mod.dispatch_context_file_read(
            ORG, 917, "org-context/rules.md")
        assert status == snap_mod.DispatchContextStatus.OK
        assert entry["missing"] is True
        assert entry["reason"] == "storage_missing"
        assert entry["content"] == ""
    finally:
        _drop_snapshots(ORG)


def test_snapshot_rel_length_is_bounded():
    """manifest 路径超过 MySQL 键列上限时必须显式失败，不得落库截断。"""
    snap_mod._ensure_rel_keys(["a" * snap_mod.REL_MAX_CHARS])
    with pytest.raises(ValueError):
        snap_mod._ensure_rel_keys(["a" * (snap_mod.REL_MAX_CHARS + 1)])
