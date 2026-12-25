import os
import sys
import pytest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(autouse=True)
def _isolated_db(monkeypatch, tmp_path):
    import sqlite3
    conn = sqlite3.connect(str(tmp_path / "t.db"))
    conn.execute("CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, full_name TEXT)")
    monkeypatch.setattr("src.kernel.session_manager.db", conn)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", __import__("threading").Lock())
    yield conn
    conn.close()


def test_s97_guard_no_is_github_in_close_chain():
    from pathlib import Path
    src = (Path(__file__).parent.parent.parent / "src" / "domains" / "runtime" / "routes" / "issues.py").read_text()
    chain = src[src.index("def _close_vcs_issues"):src.index("def _try_close_issue_for_repo")]
    assert "is_github" not in chain
    fn = src[src.index("def _try_close_issue_for_repo"):]
    fn = fn[:fn.index("\n@router")]
    import re as _re
    assert not _re.search(r'\bis_github\b\s*(=|in\b|:)', fn) and "if is_github" not in fn \
        and "is_github=" not in fn, "函数体不得使用 is_github 分叉（docstring 说明除外）"
    assert "_find_github_mirror_repo_key" not in __import__("pathlib").Path(__file__).parent.parent.parent.joinpath("src/domains/runtime/issues_center.py").read_text(), \
        "github-only 镜像薄包装必须已删除（G3 收口：镜像语义全平台化）"


def test_s97_result_dict_legacy_keys_frozen():
    from src.domains.runtime.routes.issues import _close_vcs_issues
    r = _close_vcs_issues("gitee:o/r", None, {"id": 1})
    assert r["gitcode"] == "skipped" and r["github"] == "skipped"
    assert "message" in r


@pytest.mark.xfail(reason="S97 全平台镜像外关口径被用户裁定否决（2026-11-10）：镜像外关仅「非 github 主仓→其 github 孪生」单向（#656 旧口径，见 _close_vcs_issues 内注释）；本测试编码的 gitcode 等非 github 镜像外关不再执行", strict=True)
def test_s97_primary_plus_mirror_all_platforms():
    import threading
    from src.domains.runtime.routes import issues as I
    conn = None
    import sqlite3
    with patch.object(I, "_native_issue_number", side_effect=lambda n: int(n)), \
         patch("src.domains.runtime.issues_center._mirror_repo_keys",
               return_value=["github:o/r", "gitcode:o/r"]), \
         patch.object(I, "_try_close_issue_for_repo",
                      side_effect=lambda rk, n, u: f"closed:{rk}") as m:
        r = I._close_vcs_issues("gitee:o/r", 42, {"id": 7})
    assert r["gitee"] == "closed:gitee:o/r"
    assert r["github"] == "closed:github:o/r"
    assert r["gitcode"] == "closed:gitcode:o/r"
    assert set(m.call_args_list[0][0][:1]) == {"gitee:o/r"}


def test_s97_mirror_finder_generalized():
    import threading
    import src.kernel.session_manager as SM
    import src.domains.runtime.issues_center as IC
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY)")
    for rk in ("gitcode:o/r", "github:o/r", "gitee:o/r", "gitlab:o/r", "gitcode:other/x"):
        conn.execute("INSERT INTO managed_repos VALUES (?)", (rk,))
    monkey_db = conn
    with patch.object(SM, "db", monkey_db), patch.object(SM, "db_lock", threading.Lock()):
        mirrors = IC._mirror_repo_keys("gitcode:o/r")
    assert set(mirrors) == {"github:o/r", "gitee:o/r", "gitlab:o/r"}
    assert "gitcode:other/x" not in mirrors and "gitcode:o/r" not in mirrors
    with patch.object(SM, "db", monkey_db), patch.object(SM, "db_lock", threading.Lock()):
        assert "github:o/r" in IC._mirror_repo_keys("gitcode:o/r")


def test_s97_bot_token_dispatch_per_provider():
    from src.domains.runtime.routes.issues import _try_close_issue_for_repo
    for repo_key, provider, token in (("github:o/r", "github", "GH_TOK"),
                                      ("gitee:o/r", "gitee", "GT_TOK")):
        with patch("src.domains.mgmt.public.get_repo_token_for", return_value=token) as uni:
            with patch("src.domains.runtime.vcs.api_client.VcsApiClient") as VC:
                inst = VC.return_value
                inst.get_issue_state.return_value = "open"
                inst.close_issue.return_value = {"number": 5}
                r = _try_close_issue_for_repo(repo_key, 5, {"id": 1})
            assert r == "success"
            uni.assert_called_once()
            assert VC.call_args[0][0] == provider and VC.call_args[0][1] == token
