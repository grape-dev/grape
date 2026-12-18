"""Issue #7037（用户补充问题）：凭据齐备的行不得因残留流程标记亮「!」。

现象（dev 库实测）：`managed_repos.host_status` 停在 `webhook_pending` 的 6 行里，
有 2 行 webhook_id>0、三项凭据齐备、`missing=[]`，列表卡却亮「!」（说成半截托管），
而工作台只看 `webhook_state` 显示「维护者 · Webhook 正常」——同一行两处结论打架。

根因：`_compose_host_status` 把「流程停在半路」的历史标记当现状下发。流程标记写于
当时那一步失败，成功之后没清回去；凭据事实齐备时它就是纯残留。

口径（以凭据事实为准，不以历史流程态为准）：
    1. 齐备 + 残留流程标记（webhook_pending / partial / webhook_missing / bot_missing）
       → 按「完整」下发（host_status 为空），卡片不亮信标；
    2. 齐备 + 终态（admin_required / repo_moved / repo_deleted / credential_denied）
       → 终态原样保留（这些行下一步动作不同，不能压平）；
    3. 真缺项（missing 非空）→ credential_missing，信号不丢。
"""

import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.mgmt.routes import repos as repos_mod
from src.kernel.session_manager import db, db_lock

UID = 7037001
COMPLETE = "gitcode:stale-check/complete"
ADMIN = "gitcode:stale-check/admin"
INCOMPLETE = "gitcode:stale-check/incomplete"


def _purge():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:stale-check/%'")
        except Exception as e:  # noqa: BLE001 - 表未就绪时清库失败不阻断用例
            # 静默 pass 会让「清不掉」和「没有行」看起来一样：留痕，残留行才好追。
            print(f"[fixture] purge skipped: {e}")
        db.commit()


def _insert(repo_key, host_status, webhook_id=2151034, host_user_id="42"):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, webhook_secret, host_user_id, host_status) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", webhook_id, "s3cret",
             host_user_id, host_status))
        db.commit()


def _row(repo_key):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    return {"repo_key": repo_key, "full_name": f"{owner}/{name}",
            "owner": owner, "name": name, "is_admin": True}


def _host_status(repo_key):
    rows = repos_mod._filter_repos(UID, [_row(repo_key)])
    assert len(rows) == 1, rows
    return rows[0]


def test_stale_flow_marker_is_not_reported_when_credentials_complete():
    _purge()
    try:
        _insert(COMPLETE, "webhook_pending")
        got = _host_status(COMPLETE)
        assert got["in_managed"] is True
        assert got.get("credential_complete") is True, got
        assert (got.get("host_status") or "") == "", \
            f"凭据齐备时残留的 webhook_pending 不得下发为现状: {got}"
    finally:
        _purge()


def test_terminal_status_survives_complete_credentials():
    _purge()
    try:
        _insert(ADMIN, "admin_required")
        got = _host_status(ADMIN)
        assert got.get("host_status") == "admin_required", got
    finally:
        _purge()


def test_real_missing_credential_still_reports_missing():
    _purge()
    try:
        _insert(INCOMPLETE, "webhook_pending", webhook_id=0, host_user_id="")
        got = _host_status(INCOMPLETE)
        assert got.get("host_status") == "credential_missing", got
        assert "webhook" in (got.get("missing") or []), got
    finally:
        _purge()


def test_managed_list_projection_matches_member_list():
    """`/repos/managed` 与 `/repos/member` 对同一行下发同一个 host_status。

    CS1-11：此前只有列表接口走投影，托管列表直出库里原值，同一行两个答案。
    这里真调两个接口的构建函数（同一个 DB 行），不是只钉投影函数的入参。
    """
    _purge()
    try:
        _insert(COMPLETE, "webhook_pending")
        from src.domains.mgmt.user import db as user_db
        user_db.mark_user_repo_join(UID, COMPLETE, is_join=True, is_admin=True)
        member = _host_status(COMPLETE)
        managed = repos_mod.list_managed_repos(user={"id": UID, "org_id": ""}, q="")
        rows = managed["repos"] if isinstance(managed, dict) else managed
        row = [r for r in rows if r["repo_key"] == COMPLETE]
        assert row, f"/repos/managed 未返回该行: {managed}"
        assert (row[0].get("host_status") or "") == (member.get("host_status") or "") == "", \
            f"同一行两个接口结论不一致: member={member.get('host_status')!r} " \
            f"managed={row[0].get('host_status')!r}"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (UID, COMPLETE))
            db.commit()
        _purge()