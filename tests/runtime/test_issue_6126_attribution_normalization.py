"""Issue #6126：归属解析「未映射 vs 真失败」区分 + provider/登录名归一化（复核 #6125）。

覆盖验收项：
1. 未映射登录名 → 显式 unknown（不静默 0）：台账留行 + miss 日志含 provider + 归一化登录名 + repo_key；
2. 归一化查找：登录名 trim + 大小写归一（身份域与 um 两跳同一归一值命中）；
3. 租户隔离：provider 由 repo_key 归一（github 仓不命中 gitcode 身份行，负缓存不跨 provider）；
4. 真失败（um 查询异常）≠ 未映射：不落台账、不进负缓存，日志带 provider + 归一化登录名；
5. `gcw_*` 内部自动登录名 → 宿主主体（同名有效 grape 账号）；无账号 → 显式 unknown。
"""
import pytest

from src.kernel.session_manager import db, db_lock

UID = "61261"
UID_BOT = "61262"
LOGIN = "issue6126_user"
RAW_LOGIN = "  Issue6126_User  "          # webhook 原始形态：空白 + 大小写噪声
REPO = "gitcode:acme/attr6126"
REPO_NAME = "acme/attr6126"
BOT_REPO = "gitcode:acme/attr6126bot"     # 同一登录名在此仓配置为 repo bot
PLAIN_REPO = "gitcode:acme/attr6126plain"  # 同一登录名在此仓仍未映射（用于按仓台账）
GH_REPO = "github:acme/attr6126"
GCW_LOGIN = "gcw_6126host"


def _cleanup():
    with db_lock:
        c = db.cursor()
        for _uid in (UID, UID_BOT):
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid,))
            c.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (_uid,))
        for _repo_key, _name in ((REPO, REPO_NAME),
                                 (BOT_REPO, "acme/attr6126bot"),
                                 (PLAIN_REPO, "acme/attr6126plain")):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_repo_key,))
        c.execute("DELETE FROM grape_t_user_attribution_pending "
                  "WHERE platform_login IN (?, ?, 'gcw_no_such_6126')",
                  (LOGIN, GCW_LOGIN))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    from src.domains.runtime.issues_center import clear_attribution_cache

    clear_attribution_cache()
    yield
    _cleanup()
    clear_attribution_cache()


def _seed_account(uid: str, username: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_accounts (id, username, email, status) "
            "VALUES (?, ?, ?, 1)", (uid, username, f"{username}@t.local"))
        db.commit()


def _seed_identity(uid: str, provider: str, login: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, status) "
            "VALUES (?, ?, ?, ?, 1)", (uid, provider, f"ext-{uid}", login))
        db.commit()


def _seed_repo_bot(repo_key: str, name: str, bot_login: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, bot_username) "
            "VALUES (?, ?, ?, ?, ?)",
            (repo_key, name.split("/")[0], name.split("/")[1], name, bot_login))
        db.commit()


def _seed_um(uid: str, gitcode_user: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO unified_user_mapping (user_id, gitcode_user) "
            "VALUES (?, ?)", (uid, gitcode_user))
        db.commit()


def _pending_rows(login: str, provider: str):
    from src.domains.mgmt.public import list_attribution_pending

    return [r for r in list_attribution_pending(provider, 100)
            if r["platform_login"] == login and r["provider"] == provider]


# ---------------------------------------------------------------- 1. 显式 unknown


def test_miss_is_explicit_unknown_not_silent_zero(caplog):
    """未映射 → 台账留行（归一化登录名）+ miss 日志含 provider/归一登录名/repo_key。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    with caplog.at_level("WARNING"):
        assert _get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO) is None

    # 台账记的是归一化登录名（trim + 小写），不是 webhook 原样噪声
    rows = _pending_rows(LOGIN, "gitcode")
    assert len(rows) == 1, rows
    assert rows[0]["repo_key"] == REPO
    assert rows[0]["miss_count"] == 1

    msg = " | ".join(r.message for r in caplog.records)
    assert "explicit unknown" in msg
    assert "unified_user_mapping" in msg          # #178 既有可追溯文案保留
    assert LOGIN in msg                            # 归一化登录名
    assert "provider='gitcode'" in msg
    assert REPO in msg


# ---------------------------------------------------------------- 2. 归一化查找


def test_normalized_login_hits_identity_domain():
    """身份域行存小写 → webhook 大小写/空白噪声经归一值命中（identity_hit）。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    assert str(_get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO)) == UID


def test_normalized_login_hits_um_fallback():
    """无身份行、um 列存小写 → 归一值命中 um 兜底（um_hit，两跳同一归一值）。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")   # 让 preferring_account 的 EXISTS 生效
    _seed_um(UID, LOGIN)
    assert str(_get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO)) == UID


def test_provider_case_normalized_for_lookup():
    """repo_key provider 大小写噪声（GitCode:）不再让两跳 miss（provider 归一）。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key="GitCode:acme/attr6126")) == UID


# ---------------------------------------------------------------- 3. 租户隔离


def test_tenant_isolation_by_provider():
    """身份行只属 gitcode 租户：github 仓不命中、负缓存不跨 provider 抑制。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    # github 仓 miss（provider 隔离，不跨租户命中 gitcode 身份行）
    assert _get_user_id_by_gitcode(LOGIN, repo_key=GH_REPO) is None
    assert _pending_rows(LOGIN, "github") and not _pending_rows(LOGIN, "gitcode")
    # 紧接着 gitcode 仓命中 —— github 的负缓存 (github, login) 不得把它压掉
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=REPO)) == UID


# ---------------------------------------------------------------- 4. 真失败 ≠ 未映射


def test_query_failure_is_true_failure_not_unmapped(monkeypatch, caplog):
    """um 查询异常 → 真失败：不落台账、日志带 provider+归一登录名，不冒充未映射。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    def _boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login", _boom)
    monkeypatch.setattr("src.domains.mgmt.public.mapping_user_id_preferring_account", _boom)
    monkeypatch.setattr("src.domains.mgmt.public.mapping_user_id_by_column", _boom)
    with caplog.at_level("WARNING"):
        assert _get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO) is None

    assert _pending_rows(LOGIN, "gitcode") == [], "真失败不得写待认领台账（那是未映射语义）"
    msg = " | ".join(r.message for r in caplog.records)
    assert "true failure" in msg
    assert "NOT recorded as unmapped" in msg
    assert LOGIN in msg and "provider='gitcode'" in msg and REPO in msg
    assert "explicit unknown" not in msg

    # 真失败不进负缓存：库恢复（去掉 monkeypatch 路径）后同 login 可立即重试命中
    _seed_account(UID, "issue6126_reg")
    _seed_identity(UID, "gitcode", LOGIN)
    monkeypatch.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login",
                        lambda provider, login: UID if login == LOGIN else 0)
    assert str(_get_user_id_by_gitcode(RAW_LOGIN, repo_key=REPO)) == UID


# ---------------------------------------------------------------- 5. gcw_* 内部账号


def test_gcw_internal_account_resolves_to_host_principal():
    """gcw_* 自动登录名 → 宿主主体（同名有效 grape 账号），不落台账。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID, GCW_LOGIN)      # 无 identity/um/bot 名单行，仅同名账号
    assert str(_get_user_id_by_gitcode(GCW_LOGIN, repo_key=REPO)) == UID
    assert _pending_rows(GCW_LOGIN, "gitcode") == []


def test_gcw_internal_account_without_host_account_is_explicit_unknown():
    """gcw_* 无宿主主体 → 显式 unknown（台账留行可追溯），不静默 0。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode("gcw_no_such_6126", repo_key=REPO) is None
    rows = _pending_rows("gcw_no_such_6126", "gitcode")
    assert len(rows) == 1 and rows[0]["repo_key"] == REPO


# ---------------------------------------------------------------- 6. 缓存按仓隔离


def test_miss_in_one_repo_does_not_suppress_bot_hit_in_another():
    """仓 A miss 后仓 B（同登录名配置为 repo bot）在同进程内必须 bot_hit，不被负缓存压掉。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    assert [r["repo_key"] for r in _pending_rows(LOGIN, "gitcode")] == [REPO]

    _seed_account(UID_BOT, LOGIN)
    _seed_repo_bot(BOT_REPO, "acme/attr6126bot", LOGIN)
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=BOT_REPO)) == UID_BOT


def test_miss_is_recorded_per_repo_not_shared_across_repos():
    """仓 A 的负缓存不得压掉仓 C（同登录名仍未映射）——每个仓各写自己的台账行。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    assert _get_user_id_by_gitcode(LOGIN, repo_key=PLAIN_REPO) is None

    assert {r["repo_key"] for r in _pending_rows(LOGIN, "gitcode")} == {REPO, PLAIN_REPO}
