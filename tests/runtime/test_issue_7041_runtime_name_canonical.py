"""Issue #7041：runtimes.name 归一 + canonical engine 出口字段。

判定源是 engines meta（canonical + aliases），不做前缀推断：
- 写侧：name 引擎段归一到 canonical（AISHELL→hwcloud），display/uid 身份另置。
- 读侧：每行补 canonical ``engine``；name 收敛为 canonical 键，复合名的 uid/身份
  段只留在 instance_name/engine_uid；未命中时 engine 置空且 name 保持原值。
"""
import hashlib
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_7041.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_CRED = "c7041-worker"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (_CRED,))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE '7041-%'")
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, owner_id, repo_key, org_id, status) "
            "VALUES (?,?,?,?,?,?,?,?, 'active')",
            (hashlib.sha256(_CRED.encode()).hexdigest(), _CRED, "wc-7041", "global", "admin", "", "", ""))
        cid = c.lastrowid
        rows = [
            # 17706 形态：display 名写进 name（DB 存量脏行）
            ("AISHELL", "AISHELL", "{}"),
            # 沙箱 uid 串形态：首段 canonical，尾段是会话/凭据/Provider 身份
            ("hermes:session-x:cred-y:prov-1", "hermes:session-x:cred-y:prov-1",
             '{"engine_type": "hermes", "platform": "cubesandbox"}'),
            # 只有 runtime_info.engine_type 权威锚、name 本身不可解析（空引擎上界）
            ("opencode:session-z:cred-w-prov", "opencode:session-z:cred-w-prov", "{}"),
            # 探针名：既非 canonical 也非 alias → fail-closed
            ("gt_rnt40_qa_engine", "gt_rnt40_qa_engine", "{}"),
            # 写侧归一后的复合名（首段 canonical、runtime_info 缺省 platform）：
            # 沙箱三字段须按 canonical 首段解析，不能因白名单只认 CLI 名而失配
            ("hwcloud:tpl:cube:prov-1", "hwcloud:tpl:cube:prov-1", "{}"),
        ]
        for name, dn, ri in rows:
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
                "scope, owner_id, org_id, status, runtime_info) VALUES (?,?,?,1,1,'global','','','online',?)",
                (cid, name, dn, ri))
        # 本机直连行（credential_id=0）：读时归一后，设备视图不得再把共享行 name 还原为展示名
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status, runtime_info, host_name) "
            "VALUES (0,'AISHELL','AISHELL',1,1,'local','','','online','{}','wc-7041-local')")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        # 先按凭据清行（测试内注册会改名，按 name 列表删不干净），再删凭据
        c.execute("DELETE FROM agent_runtimes WHERE credential_id IN "
                  "(SELECT id FROM runtime_credentials WHERE name=?)", (_CRED,))
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (_CRED,))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE '7041-%' OR name IN "
                  "('AISHELL','hermes:session-x:cred-y:prov-1','opencode:session-z:cred-w-prov',"
                  "'gt_rnt40_qa_engine','hwcloud:tpl:cube:prov-1')")
        db.commit()


def _user():
    return {"id": "7041", "username": "t7041", "auth_type": "jwt", "org_id": ""}


class TestWriteNormalization:
    def test_alias_and_canonical_resolve_exact(self):
        from src.domains.runtime.engine.instances import canonical_engine_exact
        assert canonical_engine_exact("AISHELL") == "hwcloud"
        assert canonical_engine_exact("aishell") == "hwcloud"
        assert canonical_engine_exact("hwcloud") == "hwcloud"
        assert canonical_engine_exact("hermes:tpl:prov:1") == "hermes"

    def test_no_prefix_inference(self):
        from src.domains.runtime.engine.instances import canonical_engine_exact
        assert canonical_engine_exact("aishell-worker-ecs-grape-de-0005") == ""
        assert canonical_engine_exact("gt_rnt40_qa_engine") == ""
        assert canonical_engine_exact("repro-probe-cli") == ""

    def test_normalize_keeps_composite_tail(self):
        from src.domains.runtime.engine.instances import normalize_engine_name
        assert normalize_engine_name("AISHELL") == "hwcloud"
        assert normalize_engine_name("aishell:tpl:prov:1") == "hwcloud:tpl:prov:1"
        assert normalize_engine_name("hermes:tpl:prov:1") == "hermes:tpl:prov:1"
        # 未命中原值返回（fail-closed）
        assert normalize_engine_name("gt_rnt40_qa_engine") == "gt_rnt40_qa_engine"

    def test_runtime_engine_prefers_validated_anchor(self):
        from src.domains.runtime.engine.instances import canonical_engine_of_runtime
        assert canonical_engine_of_runtime("AISHELL", "{}") == "hwcloud"
        assert canonical_engine_of_runtime("hermes:s:c:p", '{"engine_type": "hermes"}') == "hermes"
        assert canonical_engine_of_runtime("weird", '{"engine_type": "not-an-engine"}') == ""
        assert canonical_engine_of_runtime("weird", "{}") == ""

    def test_alias_readers_share_one_case_insensitive_key(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        assert reg.get("AISHELL") is not None, "get() 与 resolve() 同一 alias 键归一"
        assert reg.prefix_map().get("aishell") == "hwcloud"


class TestSettingsRuntimesResponse:
    def test_rows_carry_canonical_name_and_engine(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user())
        by_name = {rt["instance_name"]: rt for rt in d["runtimes"] if rt.get("worker_name") == _CRED}

        hw = next(rt for rt in by_name.values() if rt["display_name"] == "AISHELL")
        assert hw["name"] == "hwcloud", "AISHELL 存量行 name 读时归一为 canonical"
        assert hw["display_name"] == "AISHELL", "display 名保留在 display_name"

        hermes = next(rt for rt in by_name.values() if rt["engine"] == "hermes")
        assert hermes["name"] == "hermes", "沙箱 uid 串不留在 name"
        assert hermes["instance_name"].startswith("hermes:session-x"), "身份段留在 instance_name"

        probe = next(rt for rt in by_name.values() if rt["name"] == "gt_rnt40_qa_engine")
        assert probe["engine"] == "", "未命中 canonical/alias → engine 为空"
        assert probe["name"] == "gt_rnt40_qa_engine", "未命中时 name 保留原值（fail-closed）"

    def test_local_row_name_survives_device_view(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user())
        local = [rt for rt in d["runtimes"]
                 if (rt.get("credential_id") or 0) == 0 and rt.get("worker_name") == "wc-7041-local"]
        assert len(local) == 1
        row = local[0]
        assert row["engine"] == "hwcloud"
        assert row["name"] == "hwcloud", "设备视图不得把已收敛的 canonical name 还原为展示名"

        dev = next(dv for dv in d["devices"] if dv.get("device_name") == "wc-7041-local")
        card = next(x for x in dev["runtimes"] if x["id"] == row["id"])
        assert card["name"] == "AISHELL", "设备卡片仍展示 display 形式"

    def test_composite_canonical_name_yields_sandbox_fields(self):
        """首段 canonical 的复合名必须按同一归一命中沙箱白名单。"""
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user())
        row = next(rt for rt in d["runtimes"]
                   if rt.get("worker_name") == _CRED
                   and rt["instance_name"].startswith("hwcloud:tpl:cube"))
        assert row["engine"] == "hwcloud"
        assert row["is_sandbox"] is True, "canonical 首段未命中沙箱白名单 → 三字段静默失配"
        assert row["sandbox_platform"] == "cube", "四段名第 3 段是平台"
        assert row["sandbox_platform_tech"] == "cube"


class TestEngineUidSeedSingleSource:
    """engine_uid 种子 = 落库的 canonical name：注册与重派生必须同一输入。"""

    def test_seed_is_canonical_form(self):
        from src.domains.runtime.engine.instances import engine_uid_seed_name
        assert engine_uid_seed_name("AISHELL") == "hwcloud"
        assert engine_uid_seed_name("aishell:tpl:prov:1") == "hwcloud:tpl:prov:1"
        assert engine_uid_seed_name("gt_rnt40_qa_engine") == "gt_rnt40_qa_engine"

    def test_alias_and_canonical_report_derive_same_uid(self):
        from src.domains.runtime.engine.instances import engine_uid_seed_name
        from src.kernel.engine_uid import derive_engine_uid
        alias = derive_engine_uid("c1", engine_uid_seed_name("AISHELL"), "global", "", "")
        canonical = derive_engine_uid("c1", engine_uid_seed_name("hwcloud"), "global", "", "")
        assert alias == canonical, "别名上报与 canonical 上报须落到同一 engine_uid"

    def test_registration_uid_equals_rederive_of_stored_name(self):
        """注册落库后，按库中 name 重派生（646/1011 迁移口径）得到同一 uid。"""
        import types
        from src.domains.runtime.routes.runtime import runtime_register, RuntimeRegBody
        from src.kernel.engine_uid import derive_engine_uid
        with db_lock:
            cid = db.cursor().execute(
                "SELECT id FROM runtime_credentials WHERE name=?", (_CRED,)).fetchone()[0]
        body = RuntimeRegBody(device_name="wc-7041", runtimes=[{"name": "AISHELL", "version": "v1"}])
        runtime_register(body, types.SimpleNamespace(headers={}, client=None), credential_id=cid)

        with db_lock:
            c = db.cursor()
            # 凭据 uid 由注册链路首次生成，必须注册后再读
            cred_uid = c.execute("SELECT credential_uid FROM runtime_credentials WHERE id=?",
                                 (cid,)).fetchone()[0]
            name, engine_uid = c.execute(
                "SELECT name, engine_uid FROM agent_runtimes WHERE credential_id=? "
                "AND lower(display_name)='aishell'", (cid,)).fetchone()
        assert name == "hwcloud", "注册写侧 name 收敛 canonical"
        assert engine_uid == derive_engine_uid(cred_uid or "", name, "global", "", ""), \
            "重派生按库中 name 派生，须与注册写入的 uid 一致（否则下一次重派生整轨 rebase）"


class TestProbeWriteConfinedToResolvedRow:
    """F7：同一观测读一行就必须只写一行，别名拼写行不得被连带刷新。"""

    def test_one_observation_writes_only_canonical_row(self):
        from starlette.requests import Request
        from src.domains.runtime.routes.runtime import _heartbeat_impl, HeartbeatBody
        with db_lock:
            c = db.cursor()
            cid = c.execute(
                "SELECT id FROM runtime_credentials WHERE name=?", (_CRED,)).fetchone()[0]
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
                "scope, owner_id, org_id, status, runtime_info) "
                "VALUES (?,?,?,1,1,'global','','','online','{}')",
                (cid, "hwcloud", "AISHELL"))
            hw_id = c.lastrowid
            alias_id = c.execute(
                "SELECT id FROM agent_runtimes WHERE credential_id=? AND name='AISHELL'",
                (cid,)).fetchone()[0]
            db.commit()
        try:
            req = Request({"type": "http", "client": ("127.0.0.1", 0), "headers": []})
            body = HeartbeatBody(
                runtime_ids=[alias_id, hw_id],
                probe_results={"AISHELL": {"status": "fail", "error": "boom",
                                           "last_probe": "t-7041-f7"}})
            _heartbeat_impl(body, req, cid)
            with db_lock:
                c = db.cursor()
                alias_status = c.execute(
                    "SELECT probe_status FROM agent_runtimes WHERE id=?", (alias_id,)).fetchone()[0]
                hw_status = c.execute(
                    "SELECT probe_status FROM agent_runtimes WHERE id=?", (hw_id,)).fetchone()[0]
            assert hw_status == "fail", "已解析的 canonical 行应被刷新"
            assert alias_status != "fail", "同一观测不得连带刷新别名拼写行"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM agent_runtimes WHERE id=?", (hw_id,))
                db.commit()


class TestByNameResolutionConsumesCanonicalForm:
    """F8：按名解析 seam 与 engine: 值域消费注册写侧同一归一口径。"""

    def test_alias_input_resolves_canonical_stored_row(self):
        from src.domains.mgmt.user.db import get_runtime_id_by_name
        with db_lock:
            c = db.cursor()
            cid = c.execute(
                "SELECT id FROM runtime_credentials WHERE name=?", (_CRED,)).fetchone()[0]
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
                "scope, owner_id, org_id, status, runtime_info) "
                "VALUES (?,?,?,1,1,'global','','','online','{}')",
                (cid, "hwcloud", "AISHELL"))
            hw_id = c.lastrowid
            db.commit()
        try:
            assert get_runtime_id_by_name("AISHELL") == hw_id, \
                "别名键须归一到 canonical 才能命中 canonical 存量行"
        finally:
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM agent_runtimes WHERE id=?", (hw_id,))
                db.commit()

    def test_known_engine_types_normalizes_and_dedupes(self):
        from src.domains.runtime.engine.engine_select import known_engine_types
        types = known_engine_types()
        assert "hwcloud" in types, "别名存量行归一到 canonical 后进入值域"
        assert "aishell" not in types, "同一引擎的别名拼写不得另立值域项"
        assert types.count("hwcloud") == 1, "值域须归一后去重"


def test_register_without_display_keeps_old_hwcloud_display_name():
    """Issue #7401：旧 hwcloud 未上报 display_name 时展示名落 aishell，不落 canonical。"""
    import types

    from src.domains.runtime.routes.runtime import RuntimeRegBody, runtime_register

    with db_lock:
        cid = db.cursor().execute(
            "SELECT id FROM runtime_credentials WHERE name=?", (_CRED,)).fetchone()[0]
    body = RuntimeRegBody(device_name="wc-7041", runtimes=[{"name": "hwcloud", "version": "v1"}])
    runtime_register(body, types.SimpleNamespace(headers={}, client=None), credential_id=cid)

    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT name, display_name FROM agent_runtimes "
            "WHERE credential_id=? AND lower(name)='hwcloud'", (cid,)).fetchone()
    assert row and row[0] == "hwcloud"
    assert row[1] == "aishell", "旧实例展示名不得被 canonical 名 hwcloud 覆盖"


def test_register_repairs_preexisting_canonical_polluted_display_name():
    """Issue #7401：存量被 canonical 名污染的展示名在再次注册时被纠正回 aishell。"""
    import types

    from src.domains.runtime.routes.runtime import RuntimeRegBody, runtime_register

    with db_lock:
        c = db.cursor()
        cid = c.execute(
            "SELECT id FROM runtime_credentials WHERE name=?", (_CRED,)).fetchone()[0]
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status, runtime_info) "
            "VALUES (?,?,?,1,1,'global','','','online','{}')",
            (cid, "hwcloud", "hwcloud"))
        polluted_id = c.lastrowid
        db.commit()
    try:
        body = RuntimeRegBody(device_name="wc-7041",
                              runtimes=[{"name": "hwcloud", "version": "v1"}])
        runtime_register(body, types.SimpleNamespace(headers={}, client=None), credential_id=cid)
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT name, display_name FROM agent_runtimes WHERE id=?",
                (polluted_id,)).fetchone()
        assert row and row[0] == "hwcloud"
        assert row[1] == "aishell", "再次注册须纠正预置的 canonical 污染展示名"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (polluted_id,))
            db.commit()
