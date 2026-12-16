"""Issue #6425：已托管仓库凭据完整性（半截托管 → credential_missing）。

覆盖：
- 完整性口径（webhook + 验签密钥 + 推送凭据）；
- webhook 已建但缺推送凭据 → 列表不再 is_hosted，输出 credential_missing；
- 补绑托管人后状态重算恢复；
- 存量巡检脚本默认 dry-run。
"""
import importlib.util
import os
import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402

RK_MISSING = "gitcode:c6425/missing"
RK_HOST = "gitcode:c6425/host"
RK_BOT = "gitcode:c6425/bot"
RK_NOWH = "gitcode:c6425/nowebhook"
RK_LEGACY = "gitcode:c6425/legacybot"
RK_GH = "github:c6876/legacygh"
RK_GH_EXPIRED = "github:c6876/expiredgh"
RK_GH_RC = "github:c6876/rcbot"
RK_GH_CROSS = "github:c6876/crosscol"
RK_GH_DENIED = "github:c6876/deniedgh"
RK_GITEE = "gitee:c6876/legacygitee"
RK_GLCE = "gitlab_ce:c6876/legacyglce"
RK_GLCE_CROSS = "gitlab_ce:c6876/crossgl"
RK_GH_RC_DEAD = "github:c6876/rcexpired"
_KEYS = (RK_MISSING, RK_HOST, RK_BOT, RK_NOWH, RK_LEGACY, RK_GH, RK_GH_EXPIRED,
         RK_GH_RC, RK_GH_CROSS, RK_GH_DENIED, RK_GITEE, RK_GLCE, RK_GLCE_CROSS,
         RK_GH_RC_DEAD)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()
    # 测试库基线可能不含终态平台的历史列；缺列环境正是本单要覆盖的边界之一，
    # 这里按需补列（幂等），让「库里有列」与「平台卡不采信」两种情形都能断言。
    with db_lock:
        c = db.cursor()
        for _col in ("bot_github_token", "bot_gitee_token", "bot_gitlab_token",
                     "bot_gitlab_ce_token", "bot_token_status"):
            try:
                c.execute(f"ALTER TABLE managed_repos ADD COLUMN {_col} TEXT DEFAULT ''")
            except Exception as _e:  # noqa: BLE001 - 只吞「列已存在」，其它让夹具直接失败
                if "duplicate column" not in str(_e).lower():
                    raise
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            _ph = ",".join("?" * len(_KEYS))
            for sql in (
                f"DELETE FROM managed_repos WHERE repo_key IN ({_ph})",
                f"DELETE FROM grape_t_repo_credentials WHERE repo_key IN ({_ph})",
            ):
                try:
                    c.execute(sql, _KEYS)
                except Exception:
                    pass
            db.commit()

    _wipe()
    yield
    _wipe()


def _insert(repo_key, webhook_id=0, host_user_id="", webhook_secret="",
            bot_gitcode_token="", bot_github_token="", bot_gitee_token="",
            bot_gitlab_token="", bot_gitlab_ce_token="", bot_token_status=""):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, host_user_id, webhook_secret, bot_gitcode_token, "
            "bot_github_token, bot_token_status, bot_gitee_token, bot_gitlab_token, "
            "bot_gitlab_ce_token) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", webhook_id, host_user_id,
             webhook_secret, bot_gitcode_token, bot_github_token, bot_token_status,
             bot_gitee_token, bot_gitlab_token, bot_gitlab_ce_token))
        db.commit()


def _seed_rc(repo_key, *rows):
    from datetime import datetime
    from src.domains.insight import public as ins
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for cred_type, value in rows:
        ins.upsert_repo_credential_value(repo_key, cred_type, value, now)


def _repo(repo_key):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    return {"repo_key": repo_key, "full_name": f"{owner}/{name}", "owner": owner,
            "name": name, "description": "", "is_admin": True}


class TestCredentialState:
    def test_webhook_only_is_incomplete(self):
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_MISSING, webhook_id=123)
        st = managed_repo_credential_state(RK_MISSING)
        assert st["has_webhook"] is True
        assert st["has_push"] is False
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_legacy_bot_column_counts_as_push_and_secret(self):
        """Issue #6876：历史列 bot_gitcode_token 与 rc ``bot`` 行同权。

        11 月前托管的存量仓只存这一列（webhook_secret 为空、rc 表无行），
        运行侧 repo_bot 策略读的也是它 —— 判定必须把它算作推送凭据与验签口令。
        """
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_LEGACY, webhook_id=123, bot_gitcode_token="3Bk_legacy-token-24chars")
        st = managed_repo_credential_state(RK_LEGACY)
        assert st["has_webhook"] is True
        assert st["has_secret"] is True
        assert st["has_push"] is True
        assert st["complete"] is True
        assert st["missing"] == []

    def test_empty_legacy_bot_column_keeps_half_hosted(self):
        """反例：历史列为空且 rc 无行的半截托管仍必须判未托管（不因 #6876 放宽）。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_LEGACY, webhook_id=123)
        st = managed_repo_credential_state(RK_LEGACY)
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_legacy_bot_column_is_provider_scoped(self):
        """Issue #6876：历史列按平台取——github 存量仓不能因「只投影 gitcode 列」漏判。

        两列同时写值：github 仓只认 ``bot_github_token``，本仓应为 complete；
        若实现按错列取值（或「任一列非空即算」），下面的跨列反例会把差异暴露出来。
        """
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH, webhook_id=456,
                bot_gitcode_token="3Bk_" + "z" * 20,
                bot_github_token="ghp_" + "x" * 36)
        st = managed_repo_credential_state(RK_GH)
        assert st["has_webhook"] is True
        assert st["has_secret"] is True
        assert st["has_push"] is True
        assert st["complete"] is True, st
        assert st["missing"] == []

    def test_other_platform_column_does_not_count(self):
        """跨列反例：github 仓只有 gitcode 历史列有值 → 不算 github 的凭据。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH_CROSS, webhook_id=456, bot_gitcode_token="3Bk_" + "z" * 20)
        st = managed_repo_credential_state(RK_GH_CROSS)
        assert st["has_push"] is False, st
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_legacy_bot_expired_status_is_not_trusted(self):
        """结构完整 ≠ 凭据可用：bot_token_status 失效时历史列不计入。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH_EXPIRED, webhook_id=456, bot_github_token="ghp_" + "y" * 36,
                bot_token_status="expired")
        st = managed_repo_credential_state(RK_GH_EXPIRED)
        assert st["has_push"] is False
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_legacy_bot_denied_status_is_not_trusted(self):
        """失效词表与运行侧同源：denied 与 expired 同等对待（BOT_STATUS_INACTIVE）。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH_DENIED, webhook_id=456, bot_github_token="ghp_" + "d" * 36,
                bot_token_status="denied")
        st = managed_repo_credential_state(RK_GH_DENIED)
        assert st["has_push"] is False, st
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_terminal_platform_legacy_column_is_not_trusted(self):
        """平台卡 token_storage_field 为空（gitee/gitlab 终态）→ 历史列不采信。

        运行侧对空列平台直接返回空（不看 bot_gitee_token），判定侧与之同源；
        否则老部署残留的非空 bot_gitee_token 会让判定说已托管、运行取不到令牌。
        """
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GITEE, webhook_id=789, bot_gitee_token="gitee-legacy-token")
        st = managed_repo_credential_state(RK_GITEE)
        assert st["has_push"] is False, st
        assert st["complete"] is False

    def test_legacy_bot_column_for_underscored_provider(self, monkeypatch):
        """卡名含下划线（自建实例 gitlab_ce）时历史列同样采信。

        列选取用正则完整捕获平台名（gitlab_ce），行取值若再从列名按下划线切段
        反推（得到 gitlab）就会取不到位置、legacy_bot 恒 False —— 本用例锁这条。
        测试环境没有 gitlab_ce 卡，用平台卡口径的桩模拟「卡存在且声明该列」。
        """
        from src.domains.mgmt.user import db as _db
        from src.domains.mgmt.user.db import managed_repo_credential_state
        monkeypatch.setattr(_db, "_platform_token_field",
                            lambda p: "bot_gitlab_ce_token" if p == "gitlab_ce" else "")
        _insert(RK_GLCE, webhook_id=321, bot_gitlab_ce_token="glce-legacy-token")
        st = managed_repo_credential_state(RK_GLCE)
        assert st["has_webhook"] is True
        assert st["has_push"] is True, st
        assert st["complete"] is True, st

    def test_underscored_provider_cross_column_does_not_count(self, monkeypatch):
        """反例：gitlab_ce 仓只有 bot_gitlab_token 有值 → 不是本平台凭据。"""
        from src.domains.mgmt.user import db as _db
        from src.domains.mgmt.user.db import managed_repo_credential_state
        monkeypatch.setattr(_db, "_platform_token_field",
                            lambda p: "bot_gitlab_ce_token" if p == "gitlab_ce" else "")
        _insert(RK_GLCE_CROSS, webhook_id=321, bot_gitlab_token="gl-legacy-token")
        st = managed_repo_credential_state(RK_GLCE_CROSS)
        assert st["has_push"] is False, st
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_dead_status_gates_rc_bot_row_too(self):
        """失效语义对两类来源同一口径：rc ``bot`` 行被 bot_token_status 判死时不计入。

        运行侧会跳过 expired 令牌；判定侧若只看「rc 行存在」，同一仓会显示
        「已托管且凭据完整」，实际推送必失败。
        """
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH_RC_DEAD, webhook_id=456, bot_token_status="expired")
        _seed_rc(RK_GH_RC_DEAD, ("bot", "enc-gh-bot-expired"))
        st = managed_repo_credential_state(RK_GH_RC_DEAD)
        assert st["has_push"] is False, st
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_dead_status_matching_is_normalized(self):
        """存量值形态不规整（' Expired '）同样判死：与运行侧 strip().lower() 同口径。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH_RC_DEAD, webhook_id=456, bot_github_token="ghp_" + "n" * 36,
                bot_token_status="  Expired ")
        st = managed_repo_credential_state(RK_GH_RC_DEAD)
        assert st["has_push"] is False, st
        assert st["complete"] is False

    def test_terminal_platform_legacy_column_not_read_by_token_lookup(self):
        """同一事实源：终态平台的历史列判定不采信，取值读序也不回落（与运行侧一致）。"""
        from src.domains.mgmt.user.db import _repo_bot_token_value
        _insert(RK_GITEE, webhook_id=789, bot_gitee_token="gitee-legacy-token")
        assert _repo_bot_token_value(RK_GITEE) == ""

    def test_rc_bot_row_wins_without_legacy_column(self):
        """rc 为权威源：github 仓无历史列、但 rc 有 bot 行 → 完整（历史列回落不削弱 rc）。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_GH_RC, webhook_id=456)
        _seed_rc(RK_GH_RC, ("bot", "enc-gh-bot"))
        st = managed_repo_credential_state(RK_GH_RC)
        assert st["has_push"] is True
        assert st["has_secret"] is True
        assert st["complete"] is True

    def test_host_user_with_secret_is_complete(self):
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_HOST, webhook_id=123, host_user_id="user-1", webhook_secret="wh-secret")
        st = managed_repo_credential_state(RK_HOST)
        assert st["complete"] is True
        assert st["missing"] == []

    def test_repo_bot_credential_completes_push_and_secret(self):
        """路径 A：仓库级 bot token 既作推送凭据，也作 webhook 验签口令。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_BOT, webhook_id=123)
        _seed_rc(RK_BOT, ("bot", "enc-bot"))
        st = managed_repo_credential_state(RK_BOT)
        assert st["has_push"] is True
        assert st["has_secret"] is True
        assert st["complete"] is True

    def test_unmanaged_returns_none(self):
        from src.domains.mgmt.user.db import managed_repo_credential_state
        assert managed_repo_credential_state("gitcode:c6425/none") is None


class TestDegradePaths:
    """降级分支的行为与可观测性（架构 I3 / 双轨 CS8-02）。

    三条降级都指向「不采信历史列」，方向是 fail-closed；但只存历史列的存量仓会
    因此重新落到 is_hosted=false，所以每条都要有计数可查（grape_credential_legacy_judge_degrade_total）。
    """

    @staticmethod
    def _registry():
        from prometheus_client import CollectorRegistry
        from src.kernel import repo_bot_observability as _obs
        reg = CollectorRegistry()
        _obs.install(reg)
        return reg, _obs

    @staticmethod
    def _count(reg, source):
        return reg.get_sample_value(
            "grape_credential_legacy_judge_degrade_total", {"source": source}) or 0.0

    def test_probe_failure_judges_without_legacy_columns(self, monkeypatch):
        """探列失败 → 按「无历史列」判（fail-closed），并计入 probe 来源。"""
        from src.kernel import ddl_safety as _ddl
        from src.domains.mgmt.user.db import managed_repo_credential_state
        reg, _obs = self._registry()
        before = self._count(reg, "probe")
        def _boom(cursor, table):
            raise RuntimeError("information_schema unreadable")
        monkeypatch.setattr(_ddl, "table_columns", _boom)
        _insert(RK_LEGACY, webhook_id=123, bot_gitcode_token="3Bk_legacy-token-24chars")
        st = managed_repo_credential_state(RK_LEGACY)
        assert st["complete"] is False, st
        assert "push_credential" in st["missing"]
        assert self._count(reg, "probe") == before + 1

    def test_card_unavailable_does_not_trust_legacy(self, monkeypatch):
        """平台卡不可用 → 不采信历史列（不猜列名），并计入 card 来源。"""
        from src.domains.mgmt.user import db as _db
        reg, _obs = self._registry()
        before = self._count(reg, "card")
        def _boom(provider):
            raise RuntimeError("vcs_cards port not bound")
        monkeypatch.setattr(_db, "_platform_token_field", _boom)
        _insert(RK_LEGACY, webhook_id=123, bot_gitcode_token="3Bk_legacy-token-24chars")
        st = _db.managed_repo_credential_state(RK_LEGACY)
        assert st["complete"] is False, st
        assert self._count(reg, "card") >= before + 1

    def test_statement_failure_keeps_dead_status_filter(self, monkeypatch):
        """语句因历史列拼错失败 → 只丢历史列，失效排除保留（I2 的回归锁）。"""
        from src.domains.mgmt.user import db as _db
        reg, _obs = self._registry()
        before = self._count(reg, "statement")
        monkeypatch.setattr(_db, "_legacy_cred_column_map",
                            lambda cols: {"gitcode": "bot_does_not_exist_col"})
        # 失效行：历史列有值也不能被降级重新判成已托管
        _insert(RK_GH_EXPIRED, webhook_id=456, bot_github_token="ghp_" + "y" * 36,
                bot_token_status="expired")
        st = _db.managed_repo_credential_state(RK_GH_EXPIRED)
        assert st["complete"] is False, st
        assert "push_credential" in st["missing"]
        assert self._count(reg, "statement") >= before + 1

    def test_token_column_whitelist_rejects_non_identifier(self, monkeypatch):
        """卡声明值不是合法标识符 → 按无物理列处理（拼 SQL 前拦掉）。"""
        from src.domains.mgmt.user import db as _db
        monkeypatch.setattr(_db, "_platform_token_field",
                            lambda p: "bot_gitcode_token; DROP TABLE managed_repos")
        assert _db._safe_token_column("gitcode") == ""
        _insert(RK_LEGACY, webhook_id=123, bot_gitcode_token="3Bk_legacy-token-24chars")
        st = _db.managed_repo_credential_state(RK_LEGACY)
        assert st["complete"] is False, st


class TestReconcile:
    def test_marks_then_clears_after_bind(self):
        from src.domains.mgmt.user.db import (
            reconcile_credential_host_status, set_managed_repo_host_user,
            get_host_status)
        _insert(RK_MISSING, webhook_id=123, webhook_secret="wh-secret")
        reconcile_credential_host_status(RK_MISSING)
        assert get_host_status(RK_MISSING) == "credential_missing"
        # 补绑托管人（其用户凭据已在上游校验过）→ 完整
        set_managed_repo_host_user(RK_MISSING, "user-1")
        st = reconcile_credential_host_status(RK_MISSING)
        assert st["complete"] is True
        assert get_host_status(RK_MISSING) == ""


class TestFilterRepos:
    def test_half_hosted_not_hosted(self):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_MISSING, webhook_id=123)
        rows = repos_mod._filter_repos(6425, [_repo(RK_MISSING)], org_id="")
        row = rows[0]
        # is_hosted 保持对外口径「三项齐备」；存在性读 in_managed。
        assert row["in_managed"] is True
        assert row["is_hosted"] is False
        assert row["credential_complete"] is False
        assert row["credential_missing"] is True
        assert "push_credential" in row["credential_missing_fields"]
        assert row["host_status"] == "credential_missing"

    def test_complete_still_hosted(self):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_HOST, webhook_id=123, host_user_id="user-1", webhook_secret="wh-secret")
        rows = repos_mod._filter_repos(6425, [_repo(RK_HOST)], org_id="")
        row = rows[0]
        assert row["is_hosted"] is True
        assert row["credential_missing"] is False
        assert row["host_status"] != "credential_missing"


class TestCredentialGate:
    """QA BLOCK（SEMANTIC）：host_repo 成功出口门禁的判定可看护。"""

    def test_half_hosted_gated_to_credential_missing(self):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_MISSING, webhook_id=123)
        out = repos_mod._apply_credential_gate(
            RK_MISSING, {"message": "仓库托管成功", "webhook_id": 123})
        assert out["hosted"] is False
        assert out["host_status"] == "credential_missing"
        assert "push_credential" in out["missing"]

    def test_complete_passes_through(self):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_HOST, webhook_id=123, host_user_id="user-1", webhook_secret="wh-secret")
        assert repos_mod._apply_credential_gate(RK_HOST, {"message": "仓库托管成功"}) is None


class TestListManagedCredentialMissing:
    """QA BLOCK（SEMANTIC）：/repos/managed 的 credential_missing 输出可看护。"""

    def _row(self, repo_key, owner, name, webhook_id):
        return {
            "repo_key": repo_key, "repo_owner": owner, "repo_name": name,
            "full_name": f"{owner}/{name}", "webhook_id": webhook_id,
            "bot_gitcode_token": "", "gitcode_webhook_token": "", "bot_username": "",
            "created_at": "", "is_join": True, "is_admin": True, "host_status": "",
            "org_id": "", "org_name": "", "is_org_repo": False,
            "vcs_status": "", "vcs_missing": False, "vcs_missing_since": "",
            "vcs_last_error_code": "", "vcs_next_probe_at": "", "webhook_url": "",
        }

    def test_half_hosted_listed_as_credential_missing(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_MISSING, webhook_id=123)
        row = self._row(RK_MISSING, "c6425", "missing", 123)
        monkeypatch.setattr(repos_mod.user_db, "get_managed_repos", lambda *a, **k: [row])
        monkeypatch.setattr(repos_mod, "_schedule_managed_repo_metadata_refresh",
                            lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "_member_org_ids", lambda uid: set())
        out = repos_mod.list_managed_repos(user={"id": "u6425", "org_id": ""})
        r = [x for x in out["repos"] if x["repo_key"] == RK_MISSING][0]
        assert r["is_hosted"] is False, "半截托管：三项不齐，is_hosted 保持 false"
        assert r["credential_complete"] is False
        assert r["credential_missing"] is True
        assert "push_credential" in r["credential_missing_fields"]
        assert r["host_status"] == "credential_missing"

    def test_unbuilt_webhook_reports_webhook_missing(self, monkeypatch):
        """webhook 未建的托管行也是「已托管 + 缺 webhook」：三接口必须同一口径。

        Issue #7037 口径修正：只有托管行不存在才是未托管；缺 webhook 的仓同样要给
        缺项与补全入口，否则这 58 行会从「误报未托管」变成「误报完整」。
        """
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.routes import settings as settings_mod
        _insert(RK_NOWH, webhook_id=0)

        member = repos_mod._filter_repos(6425, [_repo(RK_NOWH)], org_id="")[0]
        settings_fields = settings_mod._credential_state_fields(RK_NOWH)
        row = self._row(RK_NOWH, "c6425", "nowebhook", 0)
        monkeypatch.setattr(repos_mod.user_db, "get_managed_repos", lambda *a, **k: [row])
        monkeypatch.setattr(repos_mod, "_schedule_managed_repo_metadata_refresh",
                            lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "_member_org_ids", lambda uid: set())
        out = repos_mod.list_managed_repos(user={"id": "u6425", "org_id": ""})
        managed = [x for x in out["repos"] if x["repo_key"] == RK_NOWH][0]

        for name, body in (("member", member), ("managed", managed),
                           ("settings", settings_fields)):
            # 三接口同口径：is_hosted=三项齐备（缺 webhook 即 false）；
            # 全量缺项走 missing，兼容字段 credential_missing 维持旧门控（webhook 未建为 false）。
            assert body["is_hosted"] is False, name
            assert body["credential_complete"] is False, name
            assert body["credential_missing"] is False, name
            assert "webhook" in body["missing"], name
            assert body["credential_missing"] is True, name
            assert "webhook" in body["credential_missing_fields"], name


class TestSettingsCredentialFields:
    """QA BLOCK（SEMANTIC）：设置页 gitcode-repo 完整性字段可看护。"""

    def test_half_hosted_fields(self):
        from src.domains.mgmt.routes import settings as settings_mod
        _insert(RK_MISSING, webhook_id=123)
        f = settings_mod._credential_state_fields(RK_MISSING)
        assert f["is_hosted"] is False, "半截托管：三项不齐，is_hosted 保持 false"
        assert f["credential_complete"] is False
        assert f["credential_missing"] is True
        assert "push_credential" in f["credential_missing_fields"]

    def test_complete_fields_show_host_user(self):
        from src.domains.mgmt.routes import settings as settings_mod
        _insert(RK_HOST, webhook_id=123, host_user_id="user-1", webhook_secret="wh-secret")
        f = settings_mod._credential_state_fields(RK_HOST)
        assert f["is_hosted"] is True
        assert f["credential_missing"] is False
        assert f["credential_missing_fields"] == []
        assert f["host_user_id"] == "user-1"


class TestRepogitRemediation:
    """QA BLOCK（SEMANTIC）：缺凭据阻断回传结构化补绑入口。"""

    def test_credential_missing_block_has_remediation(self, monkeypatch):
        from src.domains.runtime.engine import repogit
        monkeypatch.setattr(repogit, "_linked_repo_token", lambda rk, env: "")
        block, worktrees = repogit.target_repo_writable_block(
            [{"repo_key": "gitcode:c6425/missing", "target": True, "branch": "feat/x"}],
            "coding", 6425, env={}, record=False)
        assert worktrees == []
        assert block["remediation"]["kind"] == "bind_credential"
        assert block["remediation"]["repo_key"] == "gitcode:c6425/missing"


class TestBindHostUserEndpoint:
    """QA BLOCK：PUT /api/repos/{owner}/{repo}/host-user 写端点的行为用例。"""

    def _client(self, user, monkeypatch):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import require_no_session_token
        from src.domains.mgmt.routes import repos as repos_mod
        monkeypatch.setattr(repos_mod, "_require_repo_bot_token_owner",
                            lambda *a, **k: None)
        app.dependency_overrides[require_no_session_token] = lambda: user
        return TestClient(app), app

    def _put(self, client, owner, repo, body="__default__"):
        payload = {} if body == "__default__" else body
        return client.put(f"/api/repos/{owner}/{repo}/host-user", json=payload)

    def test_unmanaged_404(self, monkeypatch):
        client, app = self._client(
            {"id": "u-admin-6425", "username": "admin6425", "role": "admin",
             "auth_type": "api_key"}, monkeypatch)
        try:
            r = self._put(client, "c6425", "none", {"host_user_id": ""})
            assert r.status_code == 404
            assert r.json()["detail"]["error_code"] == "REPO_NOT_FOUND"
        finally:
            app.dependency_overrides.clear()

    def test_non_admin_cannot_target_other_403(self, monkeypatch):
        _insert(RK_HOST, webhook_id=123)
        client, app = self._client(
            {"id": "u-member-6425", "username": "member6425", "role": "",
             "auth_type": "api_key"}, monkeypatch)
        try:
            r = self._put(client, "c6425", "host", {"host_user_id": "someone-else"})
            assert r.status_code == 403
            assert r.json()["detail"]["error_code"] == "PERMISSION_DENIED"
        finally:
            app.dependency_overrides.clear()

    def test_admin_target_without_credential_rejected(self, monkeypatch):
        """Required 回归：管理员指定他人时按目标账号身份查凭据。

        旧实现把发起者 username 配目标 id 传入，OAuth 兜底命中发起者令牌 →
        目标无凭据也判可用。此处发起者有令牌、目标无令牌，必须 400。
        """
        from src.domains.mgmt.auth import grape_account_db as acct_db
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_HOST, webhook_id=123)
        acc = acct_db.create_grape_account("tgt6425", "tgt6425@example.com", "pw-6425")
        assert isinstance(acc, dict), acc
        target_id, target_name = acc["id"], acc["username"]
        calls = []

        def _fake_token(username, user_id="", provider="gitcode"):
            calls.append((username, user_id))
            # 发起者有令牌，目标账号没有——旧实现会命中发起者用户名而误判可用。
            return "initiator-token" if username == "admin6425" else ""

        monkeypatch.setattr(repos_mod, "get_user_token_for", _fake_token)
        client, app = self._client(
            {"id": "u-admin-6425", "username": "admin6425", "role": "admin",
             "auth_type": "api_key"}, monkeypatch)
        try:
            r = self._put(client, "c6425", "host", {"host_user_id": target_id})
            assert r.status_code == 400, r.text
            assert r.json()["detail"]["error_code"] == "TOKEN_NOT_BOUND"
            assert calls and calls[0][0] == target_name
            assert calls[0][1] == target_id
        finally:
            app.dependency_overrides.clear()
            with db_lock:
                db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (target_id,))
                db.commit()

    def test_success_binds_host_and_recomputes(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.user.db import get_host_user_id
        import src.domains.mgmt.vcs as vcs_mod
        _insert(RK_HOST, webhook_id=123, webhook_secret="wh-secret")
        monkeypatch.setattr(repos_mod, "get_user_token_for",
                            lambda username, user_id="", provider="gitcode": "tok-6425")
        # Issue #6677：补绑写库前调用 verify_token；用可用凭据桩替换上游。
        monkeypatch.setattr(vcs_mod, "create_provider", lambda p: type(
            "_P", (), {"verify_token": lambda self, t: {"login": "admin6425", "id": "1"}})())
        uid = "u-admin-6425"
        client, app = self._client(
            {"id": uid, "username": "admin6425", "role": "admin",
             "auth_type": "api_key"}, monkeypatch)
        try:
            r = self._put(client, "c6425", "host")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["host_user_id"] == uid
            assert body["is_hosted"] is True
            assert body["missing"] == []
            assert get_host_user_id(RK_HOST) == uid
        finally:
            app.dependency_overrides.clear()


class TestRepairScript:
    def _load(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "scripts", "repair_credential_missing_repos.py")
        spec = importlib.util.spec_from_file_location("repair_cred_6425", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_defaults_to_dry_run(self):
        mod = self._load()
        args = mod._parser().parse_args([])
        assert args.execute is False
        assert args.limit == 0

    def test_dry_run_reports_without_marking(self):
        from src.domains.mgmt.user.db import get_host_status
        mod = self._load()
        _insert(RK_MISSING, webhook_id=123)
        report = mod.scan_credential_missing(dry_run=True)
        item = [i for i in report["items"] if i["repo_key"] == RK_MISSING]
        assert item and item[0]["missing"]
        assert get_host_status(RK_MISSING) == ""