"""Issue #7037（A14）：写仓守卫的判据必须与动作实际需要的凭据对齐。

守卫拦的三类动作（建场景分支、A2A 派 coding/sre 任务、流水线节点派发）都只用
**推送凭据**写仓。webhook / 验签密钥是「平台收事件」的能力，缺它们不影响写仓；
按全量 `missing` 判会把「webhook 建不出来但推送可用」的仓（典型：GitHub 无仓库管理员
落 admin_required，hook 永远建不出来）的既有写路径整条锁死——这是对既有开放接口的
行为回退。

这里钉住三条口径：
    1. 只缺 webhook/验签密钥、推送凭据可用 → 放行；
    2. 缺推送凭据 → 409，且 `missing_fields` 只报阻断项，全量缺项在
       `repo_missing_fields` 里（修复入口仍拿到完整清单）；
    3. 平台管理员显式 `allow_incomplete_credentials=True` → 放行并写审计。
"""

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

RK_WEBHOOK_ONLY = "gitcode:diagscope/nohook"
RK_NO_PUSH = "gitcode:diagscope/nopush"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


def _purge():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:diagscope/%'")
        except Exception as e:  # noqa: BLE001 - 表未就绪时清库失败不阻断用例
            # 静默 pass 会让「清不掉」和「没有行」看起来一样：留痕，残留行才好追。
            print(f"[fixture] purge skipped: {e}")
        db.commit()


@pytest.fixture(autouse=True)
def _clean_rows():
    _purge()
    yield
    _purge()


def _insert(repo_key, webhook_id=0, host_user_id=""):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, host_user_id, webhook_secret) VALUES (?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", webhook_id, host_user_id, ""))
        db.commit()


def test_webhook_missing_but_push_available_is_allowed():
    """webhook 建不出来、推送凭据可用（托管人已绑）→ 建分支/派任务不该被 409 拦。"""
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete,
    )

    _insert(RK_WEBHOOK_ONLY, webhook_id=0, host_user_id="42")
    # 不抛就是放行；这里没有管理员身份，走的是普通成员路径
    require_repo_credentials_complete(RK_WEBHOOK_ONLY, "创建仓库分支",
                                      {"id": "7", "role": "user"})


def test_missing_push_credential_blocks_and_reports_full_list():
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete,
    )

    _insert(RK_NO_PUSH, webhook_id=0, host_user_id="")
    with pytest.raises(HTTPException) as ei:
        require_repo_credentials_complete(RK_NO_PUSH, "创建仓库分支",
                                          {"id": "7", "role": "user"})
    assert isinstance(ei.value.detail, dict), ei.value.detail
    detail = ei.value.detail
    assert ei.value.status_code == 409
    assert detail["error_code"] == "REPO_CREDENTIAL_INCOMPLETE"
    # 阻断项只报本次动作真正缺的凭据
    assert detail["missing_fields"] == ["push_credential"], detail
    # 修复清单仍是全量（webhook / 验签密钥同样缺）
    assert {"webhook", "webhook_secret"} <= set(detail["repo_missing_fields"]), detail


def test_platform_admin_can_force_with_audit(monkeypatch):
    from src.domains.mgmt.user.repo_credential_guard import (
        require_repo_credentials_complete,
    )

    audited = {}

    def _fake_log(name, **kw):
        audited["name"] = name
        audited["detail"] = kw.get("detail")

    import src.domains.mgmt.auth.audit as _audit
    monkeypatch.setattr(_audit, "log_audit", _fake_log)

    _insert(RK_NO_PUSH, webhook_id=0, host_user_id="")
    require_repo_credentials_complete(
        RK_NO_PUSH, "创建仓库分支", {"id": "1", "role": "admin"},
        allow_incomplete_credentials=True)
    assert audited.get("name") == "repo_credential_incomplete_forced"
    assert audited["detail"]["missing"] == ["webhook", "webhook_secret", "push_credential"]