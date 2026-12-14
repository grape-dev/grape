"""托管仓 repo_name 必须等于 repo_key 路径段（2026-12-14 误删事故守卫）。

事故：GitCode 的 `name` 字段是展示名（中文/改名后与路径不一致）。元数据刷新把它
写进 managed_repos.repo_name，探活拿它拼 `/repos/{owner}/{repo_name}` 得到 404；
第二次"复核"用同一个坏路径换 bot token 再打一次，照样 404，于是「双信号确认删除」
把好好的仓（HmosDevBPC/harmony-admin-platform 等三个）级联清理掉了。

三条守卫：
1. 元数据刷新只回写路径（full_name 的末段），不写展示名；
2. 探活的 URL slug 只取 repo_key（单一事实源），不读 repo_name 列；
3. add_managed_repo 落库时把 repo_name 归一为 repo_key 路径段。

敏感信息：无真实仓库名/凭据（测试数据 + mock）。
"""
import os
import sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from unittest.mock import patch  # noqa: E402

RK = "gitcode:testorg/real-path"
DISPLAY_NAME = "展示名-改名后"


class _Recorder:
    """记录被请求的裸 URL（去掉 access_token），一律回 200。"""

    def __init__(self):
        self.urls = []

    def __call__(self, req, timeout=None):
        url = getattr(req, "full_url", str(req))
        self.urls.append(url.split("?access_token=", 1)[0].split("&access_token=", 1)[0])

        class _R:
            def read(self_inner):
                return b"[]"

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

        return _R()


class TestProbeSlugFromRepoKey:

    def test_probe_uses_repo_key_path_not_repo_name(self):
        """repo_name 是展示名时，探活仍按 repo_key 的路径拼 URL。"""
        from src.domains.mgmt.routes import repos as repos_mod

        rec = _Recorder()
        with patch.object(repos_mod, "user_db") as udb, \
                patch.object(repos_mod, "_probe_repo_token", return_value="tok"), \
                patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                      return_value={"username": "t"}), \
                patch("urllib.request.urlopen", side_effect=rec):
            udb.get_managed_repos.return_value = [{
                "repo_key": RK, "repo_owner": "testorg", "repo_name": DISPLAY_NAME,
                "webhook_id": 0}]
            repos_mod._probe_stale_repos(1)

        assert "https://gitcode.com/api/v5/repos/testorg/real-path" in rec.urls
        assert not any(DISPLAY_NAME in u for u in rec.urls), rec.urls
        udb.remove_managed_repo.assert_not_called()


class TestMetadataRefreshWritesPath:

    def test_refresh_writes_path_slug_not_display_name(self):
        from src.domains.mgmt import managed_repo_metadata as m

        m.refreshed_at.clear()
        # 存量行被写坏（repo_name=展示名） → 刷新应把它纠正回路径
        row = {"repo_key": RK, "repo_owner": "testorg", "repo_name": DISPLAY_NAME,
               "full_name": "testorg/real-path"}
        info = {"id": 11044377, "name": DISPLAY_NAME, "full_name": "testorg/real-path"}
        with patch("src.domains.runtime.public.VcsApiClient") as vc, \
                patch("src.domains.mgmt.routes.repos._probe_repo_token", return_value="tok"), \
                patch("src.domains.mgmt.user.db.update_managed_repo_metadata",
                      return_value=True) as upd:
            vc.return_value.get_repo_info.return_value = info
            m.refresh({"id": 1, "username": "t"}, [row])

        upd.assert_called_once()
        args = upd.call_args[0]
        assert args[2] == "real-path", args
        assert DISPLAY_NAME not in args


class TestAddManagedRepoNormalizes:

    @pytest.fixture(scope="session", autouse=True)
    def _ensure_tables(self):
        from src.api import db_setup
        db_setup.init_database()

    def test_repo_name_becomes_path_slug(self):
        from src.domains.mgmt.user.db import add_managed_repo, get_all_managed_repos
        add_managed_repo(RK, "testorg", DISPLAY_NAME)
        rec = next((r for r in get_all_managed_repos() if r.get("repo_key") == RK), None)
        assert rec and rec.get("repo_name") == "real-path", rec