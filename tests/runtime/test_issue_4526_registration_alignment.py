"""Issue #4526 B 档：注册期模型对齐上报 + 服务端落库/查询。

锁定的 seam：
  - worker `_discover_local_runtimes()`：hermes 与 opencode 同口径校验，`misaligned`
    只把**该引擎** healthy=False，并把 `model_alignment` 随注册 payload 上报；
  - `engine.model_alignment.apply_registration_state()`：写
    `model_alignment / model_alignment_reason / model_checked_at` 三列，
    `misaligned` → 该行 `healthy=0`（单向，不把 healthy 回写 1）；
  - 迁移 `202611270006` 已登记（同号会被台账判「已执行」跳过 DDL）；
  - 引擎列表/详情查询已带三列（平台可查询：`/settings/agent-runtimes`）。
"""
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.domains.runtime.engine import agent as agent_mod  # noqa: E402
from src.domains.runtime.engine import acp_bootstrap, backend_capability, provider_check, registry  # noqa: E402
from src.domains.runtime.engine import model_alignment  # noqa: E402


def _stub_engine_deps(monkeypatch):
    monkeypatch.setattr(acp_bootstrap, "_ensure_hermes_acp", lambda cli: True)
    monkeypatch.setattr(provider_check, "validate_engine_llm_provider",
                        lambda name, **kw: {"engine": name, "ok": True, "provider": "gw",
                                            "reason": "", "source": "test"})
    monkeypatch.setattr(backend_capability, "probe_engine_capability",
                        lambda name, cli=None, **kw: {"status": "unknown", "reason": "",
                                                      "engine": name, "command": "",
                                                      "executable": ""})


def test_discover_hermes_misaligned_blocks_only_that_engine(monkeypatch):
    """hermes 不对齐 → healthy=False + model_alignment=misaligned；同机其它引擎不受影响。"""
    _stub_engine_deps(monkeypatch)
    monkeypatch.setattr(registry, "discover_runtimes", lambda: [
        {"name": "hermes", "installed": True, "cli_path": sys.executable},
        {"name": "codex", "installed": True, "cli_path": sys.executable},
    ])
    monkeypatch.setattr(registry, "validate_registration_model",
                        lambda name, **kw: ({
                            "engine": name, "status": "misaligned",
                            "message": "hermes 配置模型名 dead-model 不在网关可用列表"}
                            if name == "hermes" else
                            {"engine": name, "status": "ok", "message": "ok"}))
    out = {r["name"]: r for r in agent_mod._discover_local_runtimes()}
    assert out["hermes"]["healthy"] is False, "misaligned hermes 不得健康注册"
    ma = out["hermes"]["model_alignment"]
    assert ma["status"] == "misaligned"
    assert "dead-model" in ma["reason"]
    assert ma["checked_at"], "必须带检查时间（平台展示/排障）"
    assert out["codex"]["healthy"] is True, "同机其它引擎不受影响"
    assert out["codex"]["model_alignment"] is None, "非模型引擎不上报对齐状态"


def test_discover_hermes_unreachable_keeps_healthy(monkeypatch):
    """网关不可达不得误拒（不误杀原则）。"""
    _stub_engine_deps(monkeypatch)
    monkeypatch.setattr(registry, "discover_runtimes", lambda: [
        {"name": "hermes", "installed": True, "cli_path": sys.executable}])
    monkeypatch.setattr(registry, "validate_registration_model",
                        lambda name, **kw: {"engine": name, "status": "unreachable",
                                            "message": "gateway down"})
    out = agent_mod._discover_local_runtimes()[0]
    assert out["healthy"] is True
    assert out["model_alignment"]["status"] == "unreachable"


def test_discover_reports_opencode_ok(monkeypatch):
    """opencode 对齐时也上报 ok（平台标签非空，可区分「未上报」与「已通过」）。"""
    _stub_engine_deps(monkeypatch)
    monkeypatch.setattr(registry, "discover_runtimes", lambda: [
        {"name": "opencode", "installed": True, "cli_path": sys.executable}])
    monkeypatch.setattr(registry, "validate_registration_model",
                        lambda name, **kw: {"engine": name, "status": "ok",
                                            "message": "所有模型在可用列表"})
    out = agent_mod._discover_local_runtimes()[0]
    assert out["healthy"] is True
    assert out["model_alignment"]["status"] == "ok"


def test_model_gate_streak_read_from_state_file(tmp_path, monkeypatch):
    """C 档计数随注册上报（安装期写 <streak>\t<reason>\t<state>）。"""
    state = tmp_path / "model_gate_failures"
    state.write_text("3\tdead-model\tmisaligned\n", encoding="utf-8")
    monkeypatch.setenv("GRAPE_MODEL_GATE_STATE_FILE", str(state))
    assert agent_mod._model_gate_consecutive_failures() == 3
    payload = agent_mod._model_alignment_payload("misaligned", "dead-model")
    assert payload["consecutive_failures"] == 3


def test_model_gate_streak_read_from_sandbox_install_etc(tmp_path, monkeypatch):
    """沙箱安装形态：`CFG_DIR=<INSTALL_DIR>/etc`（install-worker.sh:208）也要能读到。

    复审 Minor：docstring 声称候选含 `<INSTALL_DIR>/etc`，实现里却只有
    env → config_dir() → /etc/grape，沙箱安装期写的计数平台侧恒 0。
    """
    from src.domains.runtime.engine import os_adapter as os_adapter_mod

    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "model_gate_failures").write_text("2\tdead-model\tmisaligned\n", encoding="utf-8")
    monkeypatch.delenv("GRAPE_MODEL_GATE_STATE_FILE", raising=False)
    monkeypatch.setenv("RUNTIME_INSTALL_DIR", str(tmp_path))
    # 隔离宿主机真实 ~/.grape，避免既有文件抢走首命中
    monkeypatch.setattr(os_adapter_mod, "config_dir", lambda: str(tmp_path / "no-home-cfg"))
    assert str(etc / "model_gate_failures") in agent_mod._model_gate_state_file_candidates()
    assert agent_mod._model_gate_consecutive_failures() == 2


def _db_with_runtimes():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, healthy INTEGER DEFAULT 1, "
        "model_alignment VARCHAR(32) DEFAULT '', model_alignment_reason VARCHAR(255) DEFAULT '', "
        "model_checked_at VARCHAR(64) DEFAULT '')")
    conn.execute("INSERT INTO agent_runtimes (id, healthy) VALUES (7, 1)")
    return conn


def test_apply_registration_state_misaligned_drops_this_engine_only():
    conn = _db_with_runtimes()
    res = model_alignment.apply_registration_state(
        conn.cursor(), 7, "hermes",
        {"status": "misaligned", "reason": "missing dead-model",
         "checked_at": "2026-11-27T00:00:00+00:00"})
    assert res["applied"] is True
    row = conn.execute("SELECT healthy, model_alignment, model_alignment_reason, "
                       "model_checked_at FROM agent_runtimes WHERE id=7").fetchone()
    assert row[0] == 0, "misaligned → 该引擎健康注册被拒"
    assert row[1] == "misaligned" and "dead-model" in row[2]
    assert row[3] == "2026-11-27T00:00:00+00:00"


def test_apply_registration_state_ok_writes_columns_without_flipping_healthy():
    conn = _db_with_runtimes()
    conn.execute("UPDATE agent_runtimes SET healthy=0 WHERE id=7")
    model_alignment.apply_registration_state(
        conn.cursor(), 7, "hermes", {"status": "ok", "reason": "aligned"})
    row = conn.execute("SELECT healthy, model_alignment FROM agent_runtimes WHERE id=7").fetchone()
    assert row[1] == "ok"
    assert row[0] == 0, "对齐不回写 healthy=1（CLI/ACP 健康由注册与 #700 守卫决定）"


def test_apply_registration_state_skips_when_not_reported():
    conn = _db_with_runtimes()
    res = model_alignment.apply_registration_state(conn.cursor(), 7, "hermes", None)
    assert res["applied"] is False
    row = conn.execute("SELECT model_alignment FROM agent_runtimes WHERE id=7").fetchone()
    assert row[0] == "", "旧 worker 未上报不得写脏列"


def test_apply_registration_state_keeps_streak_for_platform_record():
    conn = _db_with_runtimes()
    model_alignment.apply_registration_state(
        conn.cursor(), 7, "hermes",
        {"status": "misaligned", "reason": "dead-model", "consecutive_failures": 3})
    reason = conn.execute("SELECT model_alignment_reason FROM agent_runtimes WHERE id=7").fetchone()[0]
    assert "consecutive_failures=3" in reason, "C 档告警须在平台记录里可查"


def test_apply_registration_state_keeps_streak_marker_with_full_length_reason():
    """复审 Required：255 字原因 + streak=3 → 标记不得被截掉（先留位再截 reason）。"""
    conn = _db_with_runtimes()
    model_alignment.apply_registration_state(
        conn.cursor(), 7, "hermes",
        {"status": "misaligned", "reason": "m" * 255, "consecutive_failures": 3})
    reason = conn.execute("SELECT model_alignment_reason FROM agent_runtimes WHERE id=7").fetchone()[0]
    assert len(reason) <= 255, "落库列宽 255，超长会被 DB 截断/报错"
    assert "consecutive_failures=3" in reason, "长 reason 不得把 C 档标记截掉"


def test_apply_registration_state_omits_streak_marker_when_aligned():
    """复审 Required：ok + streak=3 不追加标记（C 档告警只对失败态有意义）。"""
    conn = _db_with_runtimes()
    model_alignment.apply_registration_state(
        conn.cursor(), 7, "hermes",
        {"status": "ok", "reason": "aligned", "consecutive_failures": 3})
    reason = conn.execute("SELECT model_alignment_reason FROM agent_runtimes WHERE id=7").fetchone()[0]
    assert reason == "aligned", f"ok 态不得写 C 档标记: {reason!r}"


def test_normalize_status_enum_and_unknown_fallback():
    assert model_alignment.normalize({"status": "no_config"})["status"] == "skipped"
    assert model_alignment.normalize({"status": "disabled"})["status"] == "skipped"
    assert model_alignment.normalize({"status": "weird-new-state"})["status"] == "skipped"
    assert set(model_alignment.ALIGNMENT_STATUSES) == {"ok", "misaligned", "unreachable", "skipped"}


def test_migration_registered_and_ddl_has_columns():
    db_setup = (ROOT / "src" / "api" / "db_setup.py").read_text(encoding="utf-8")
    # 202611270005 已被基线 feedback-issue-dedupe-quota 占用（PR #2420 rebase 后改号），
    # 本迁移取 202611270006；同号会被台账判「已执行」而永久跳过 DDL（#3759 口径）。
    assert 'version="202611270006"' in db_setup
    assert 'version="202611270005"' in db_setup          # 基线占用者仍在册
    assert 'name="issue4526-model-alignment-columns"' in db_setup
    assert db_setup.count('version="202611270006"') == 1
    ddl = (ROOT / "src" / "domains" / "runtime" / "schema_ddl.py").read_text(encoding="utf-8")
    for col in ("model_alignment", "model_alignment_reason", "model_checked_at"):
        assert f"{col} " in ddl, f"新装库 DDL 缺列 {col}"


def test_engine_list_query_carries_alignment_columns():
    """平台可查询：引擎列表两路查询与列序真源都带三列（否则接口恒空串）。"""
    from src.domains.runtime.public import _ANY_QUERIES, _RUNTIME_COLS, RUNTIME_COL_INDEX

    for col in ("model_alignment", "model_alignment_reason", "model_checked_at",
                "credential_uid"):
        assert col in _RUNTIME_COLS, f"列序真源 _RUNTIME_COLS 缺 {col}"
        assert col in RUNTIME_COL_INDEX, f"下标映射缺 {col}"
        for qname in ("runtimes_all", "runtimes_by_scope"):
            assert col in _ANY_QUERIES[qname], f"{qname} 查询缺列 {col}"


#: 引擎列表两路查询的哨兵行（每列取值互不相同，任何下标错位都能被断言抓到）。
_RUNTIME_ROW_SENTINEL = {
    "id": 7, "name": "hermes", "display_name": "Hermes", "installed": 1,
    "cli_path": "/usr/bin/hermes-sentinel", "version": "9.9.9",
    "healthy": 1, "pip_package": "hermes-pkg-sentinel",
    "updated_at": "2026-11-27T00:00:00+00:00", "scope": "global", "owner_id": "",
    "credential_id": 42, "status": "online",
    "last_seen_at": "2026-11-27T01:00:00+00:00",
    "local_skills": '["skill-a"]', "skill_scan_result": '["scan-b"]',
    "agent_tags": '["tag-c"]', "host_name": "host-sentinel", "max_concurrent": 5,
    "scene_tags": '["default","scene-d"]', "alias": "alias-e",
    "worker_version": "w-9.9.9", "org_id": 3,
    "spawn_fail_degraded_at": "2026-11-25T00:00:00+00:00",
    "detached_from_scenes_at": "2026-11-24T00:00:00+00:00",
    "probe_spawn_fail_count": 2, "engine_uid": "engine-uid-sentinel",
    "model_alignment": "misaligned", "model_alignment_reason": "reason-sentinel",
    "model_checked_at": "checked-at-sentinel", "credential_uid": "cred-uid-sentinel",
}


def _runtime_row_db():
    """按运行时域真实列序（``_RUNTIME_COLS``）建表并插一行哨兵值。

    建表列序与查询列序共用同一个元组，因此本夹具能直接暴露「SQL 列表 ↔ 行下标 ↔
    dict 出口」三者之间的任何错位（复审 Critical 即该错位：30 列行按 r[28..30] 取）。
    """
    from src.domains.runtime.public import _RUNTIME_COLS

    ints = {"id", "installed", "healthy", "credential_id", "max_concurrent",
            "org_id", "probe_spawn_fail_count"}
    conn = sqlite3.connect(":memory:")
    body = [("id", "INTEGER PRIMARY KEY")] + [
        (c, "INTEGER" if c in ints else "TEXT") for c in _RUNTIME_COLS if c != "id"]
    conn.execute("CREATE TABLE agent_runtimes (%s)"
                 % ", ".join("`%s` %s" % (n, t) for n, t in body))
    conn.execute(
        "INSERT INTO agent_runtimes (%s) VALUES (%s)"
        % (", ".join("`%s`" % c for c in _RUNTIME_COLS),
           ", ".join("?" for _ in _RUNTIME_COLS)),
        [_RUNTIME_ROW_SENTINEL[c] for c in _RUNTIME_COLS])
    return conn


def test_rows_to_runtimes_attributes_alignment_columns_by_position():
    """行为级：真实 31 列行 → `_rows_to_runtimes` 出口字段归属必须正确。

    复审 Critical 复现的是「字段错位」——用源码字面量断言（`'"model_alignment": (r[28]'`）
    只会把错误偏移锁成「通过」；这里改为实测：跑真实具名查询、按真实列序取行、
    逐字段比对哨兵值。
    """
    from src.domains.mgmt.user.db import _rows_to_runtimes
    from src.domains.runtime.public import _ANY_QUERIES, _RUNTIME_COLS

    conn = _runtime_row_db()
    rows = conn.execute(_ANY_QUERIES["runtimes_all"]).fetchall()
    assert len(rows) == 1
    assert len(rows[0]) == len(_RUNTIME_COLS), \
        "具名查询列数必须与列序真源一致（多/少一列即下标错位）"

    rt = _rows_to_runtimes(rows)[0]
    assert rt["model_alignment"] == "misaligned", rt
    assert rt["model_alignment_reason"] == "reason-sentinel", rt
    assert rt["model_checked_at"] == "checked-at-sentinel", rt
    assert rt["engine_uid"] == "engine-uid-sentinel", rt
    assert rt["credential_uid"] == "cred-uid-sentinel", \
        "credential_uid 必须是本列值（复审实测错位成了 model_alignment 值）"
    # 换算/默认值口径不得被错位污染
    assert rt["id"] == 7 and rt["credential_id"] == 42
    assert rt["probe_spawn_fail_count"] == 2 and rt["max_concurrent"] == 5
    assert rt["scene_tags"] == ["default", "scene-d"]
    assert rt["local_skills"] == ["skill-a"] and rt["agent_tags"] == ["tag-c"]


def test_rows_to_runtimes_scoped_query_keeps_same_attribution():
    """行为级：`runtimes_by_scope`（第二路口）字段归属与全量查询同口径。"""
    from src.domains.mgmt.user.db import _rows_to_runtimes
    from src.domains.runtime.public import _ANY_QUERIES

    conn = _runtime_row_db()
    rows = conn.execute(
        _ANY_QUERIES["runtimes_by_scope"], ("global", "")).fetchall()
    assert len(rows) == 1
    rt = _rows_to_runtimes(rows)[0]
    assert rt["model_alignment"] == "misaligned"
    assert rt["model_alignment_reason"] == "reason-sentinel"
    assert rt["model_checked_at"] == "checked-at-sentinel"
    assert rt["credential_uid"] == "cred-uid-sentinel"


def test_rows_to_runtimes_tolerates_legacy_short_rows():
    """旧库/旧 worker：短行（缺新列）不得越界，恒空串。"""
    from src.domains.mgmt.user.db import _rows_to_runtimes
    from src.domains.runtime.public import RUNTIME_COL_INDEX

    short = [""] * (RUNTIME_COL_INDEX["engine_uid"] + 1)
    short[0] = 1
    short[RUNTIME_COL_INDEX["name"]] = "hermes"
    rt = _rows_to_runtimes([tuple(short)])[0]
    assert rt["model_alignment"] == "" and rt["model_alignment_reason"] == ""
    assert rt["model_checked_at"] == "" and rt["credential_uid"] == ""
