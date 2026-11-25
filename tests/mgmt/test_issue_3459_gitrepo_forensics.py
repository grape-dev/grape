"""Issue #3459：git-repo 取证命令（contents / tree / commits）可用性缺陷修复回归。

守住三处公开 seam（全部经 TestClient 打 /api/git-repo/* 端点，不测内部）：
- commits：上游空提交列表 → 显式 404 且**区分**空仓库（无分支）/ 默认分支无历史 /
  sha 不可解析；`ref` 参数显式 400 并指引 `--sha`（FastAPI 默认静默忽略未知参数，
  会让 `?ref=` 悄悄返回默认分支历史）；禁止静默返回 []；
- tree --path <dir>：子目录单层清单（上游 git/trees 无子路径参数 → contents 组合降级，
  语义等价）；path 指向文件 → 400（contents 降级与 GitHub 递归前缀过滤同口径）；
  GitHub 递归前缀无命中 → 404；depth=recursive 维持既有显式 400（GitCode）不变；
- contents：目录清单上游截断检测 + 显式告警包络（count/truncated/warning），
  包络 count 与 entries 长度自洽、条目逐条可取（条数-vs-raw 一致性）；小目录透传零回归；
- 契约锁定：gitrepo_commits 参数面无 ref（--ref 由服务端显式拒绝 + --sha 指引），
  gitrepo_tree 参数面新增 path。
"""
import json

import pytest
from fastapi.testclient import TestClient

from src.api.git_repo_api import _CONTENTS_TRUNCATION_SUSPECT_THRESHOLD
from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

UID = 987459
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_3459"
BASE = f"/api/git-repo/{OWNER}/{REPO}"


@pytest.fixture(autouse=True)
def gclient(monkeypatch):
    """认证依赖覆盖 + 返回 TestClient（用例直接使用该 client，不重复构造）。"""
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "git_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


def _routed_req_mock(route, recorded=None):
    """按 URL 子串路由的原生 API mock（同 test_git_repo_tree_slash_ref 口径）。

    `recorded` 仅在用例需要断言调用面时传入；无需断言时保持 None，不制造未读变量。
    """
    def _fake_req(method, url, token="", body=None):
        if recorded is not None:
            recorded.append({"method": method, "url": url, "token": token, "body": body})
        for key, resp in route.items():
            if key in url:
                return resp
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}
    return _fake_req


def _dir_entry(name, path, typ="file"):
    return {"name": name, "path": path, "sha": f"sha-{name}", "type": typ,
            "size": 100 if typ == "file" else None}


# ===================== Seam C：contents 截断检测 + 显式告警 =====================

class TestContentsTruncation:
    def test_small_dir_passthrough_zero_regression(self, gclient, monkeypatch):
        """小目录清单 → 原样数组透传，零回归（无包络、无告警）。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({
                "/contents/scripts": [_dir_entry("a.py", "scripts/a.py")]}))
        r = gclient.get(f"{BASE}/contents/scripts?ref=main")
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, list) and body[0]["name"] == "a.py"

    def test_file_content_dict_passthrough(self, gclient, monkeypatch):
        """单文件内容（dict）→ 原样透传，不受截断逻辑影响。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({
                "/contents/README.md": {"name": "README.md", "type": "file", "content": "aGk="}}))
        r = gclient.get(f"{BASE}/contents/README.md?ref=main")
        assert r.status_code == 200
        assert r.json()["type"] == "file"

    def test_big_dir_truncation_envelope_subdir(self, gclient, monkeypatch):
        """大目录（达截断嫌疑阈值）→ 显式包络：entries/count/truncated=true/warning。"""
        big = [_dir_entry(f"f{i}.py", f"scripts/f{i}.py")
               for i in range(_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD)]
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/contents/scripts": big}))
        r = gclient.get(f"{BASE}/contents/scripts?ref=main")
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, dict)
        assert body["truncated"] is True
        assert body["count"] == _CONTENTS_TRUNCATION_SUSPECT_THRESHOLD
        assert len(body["entries"]) == _CONTENTS_TRUNCATION_SUSPECT_THRESHOLD
        assert "截断" in body["warning"]
        assert str(_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD) in body["warning"]

    def test_big_dir_truncation_envelope_root(self, gclient, monkeypatch):
        """根目录 contents 大目录 → 同样显式截断包络；count 与 entries 长度自洽。"""
        big = [_dir_entry(f"f{i}", f"f{i}")
               for i in range(_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD + 200)]
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/contents/": big}))
        r = gclient.get(f"{BASE}/contents?ref=main")
        assert r.status_code == 200
        body = r.json()
        assert body["truncated"] is True
        assert body["count"] == _CONTENTS_TRUNCATION_SUSPECT_THRESHOLD + 200
        assert body["count"] == len(body["entries"])

    def test_just_below_threshold_passthrough(self, gclient, monkeypatch):
        """阈值下（阈值-1 条）→ 仍原样数组透传（保守阈值上界才标记）。"""
        small = [_dir_entry(f"f{i}.py", f"scripts/f{i}.py")
                 for i in range(_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD - 1)]
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/contents/scripts": small}))
        r = gclient.get(f"{BASE}/contents/scripts?ref=main")
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_one_entry_above_threshold_envelope(self, gclient, monkeypatch):
        """阈值 +1 条 → 包络（下界 999 透传 / 上界 1001 拦截的边界夹具）。"""
        big = [_dir_entry(f"f{i}.py", f"scripts/f{i}.py")
               for i in range(_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD + 1)]
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/contents/scripts": big}))
        body = gclient.get(f"{BASE}/contents/scripts?ref=main").json()
        assert body["truncated"] is True
        assert body["count"] == len(body["entries"]) == _CONTENTS_TRUNCATION_SUSPECT_THRESHOLD + 1

    def test_listing_entries_all_individually_addressable(self, gclient, monkeypatch):
        """条数-vs-raw 一致性：清单里每个条目都能按同 ref 单独取回，且 sha 对得上。

        上游 contents 无分页参数（无第二页可对账），故以「逐条可取」+「count 自洽」
        作为可执行的完整性对账口径（不放大成请求路径内的 N 次上游调用）。
        """
        entries = [_dir_entry("a.py", "scripts/a.py"), _dir_entry("b.py", "scripts/b.py"),
                   _dir_entry("sub", "scripts/sub", "dir")]
        route = {}
        for e in entries:  # 长 key 先插，避免被目录 key 前缀抢先命中
            route[f"/contents/{e['path']}"] = {"name": e["name"], "path": e["path"],
                                               "sha": e["sha"], "type": e["type"]}
        route["/contents/scripts"] = entries
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _routed_req_mock(route))
        body = gclient.get(f"{BASE}/contents/scripts?ref=main").json()
        assert isinstance(body, list) and len(body) == len(entries)
        for e in body:
            one = gclient.get(f"{BASE}/contents/{e['path']}?ref=main")
            assert one.status_code == 200
            assert one.json()["sha"] == e["sha"]


# ===================== Seam D：契约锁定（#3459 参数面） =====================

class TestContractLock:
    def test_commits_params_no_ref_tree_has_path(self):
        """契约：gitrepo_commits 参数面=per_page+sha（ref 由服务端显式 400 拒绝，不进契约）；
        gitrepo_tree 参数面含 path（--path 子目录检索）。"""
        from src.api.openapi import custom_openapi
        schema = custom_openapi(app)
        commits = schema["paths"][f"/api/git-repo/{{owner}}/{{repo}}/commits"]["get"]
        names = {p["name"] for p in commits.get("parameters", []) if p.get("in") == "query"}
        assert names == {"per_page", "sha"}
        tree = schema["paths"][f"/api/git-repo/{{owner}}/{{repo}}/tree"]["get"]
        tnames = {p["name"] for p in tree.get("parameters", []) if p.get("in") == "query"}
        assert tnames == {"ref", "depth", "path"}


# ===================== Seam B：tree --path 子目录单层清单 =====================

class TestTreePathSubdir:
    def test_path_subdir_single_level_via_contents_fallback(self, gclient, monkeypatch):
        """tree --path <dir> 单层 → 上游 git/trees 无子路径参数，contents 组合降级。"""
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({
                "/contents/scripts": [
                    _dir_entry("a.py", "scripts/a.py"),
                    _dir_entry("sub", "scripts/sub", "dir"),
                ]}, recorded))
        r = gclient.get(f"{BASE}/tree?path=scripts&ref=main&depth=single")
        assert r.status_code == 200
        # 降级调用必须打 contents 子路径，且 ref 透传
        calls = [c["url"] for c in recorded if "/contents/scripts" in c["url"]]
        assert calls and "ref=main" in calls[-1]
        body = r.json()
        assert body["path"] == "scripts"
        assert body["count"] == 2
        assert body["truncated"] is False
        assert {e["name"] for e in body["tree"]} == {"a.py", "sub"}
        types = {e["name"]: e["type"] for e in body["tree"]}
        assert types["a.py"] == "blob" and types["sub"] == "tree"
        assert body["tree"][0]["path"] == "scripts/a.py"

    def test_path_subdir_empty_ref_default_branch(self, gclient, monkeypatch):
        """ref 空 → ref 参数剥离，上游按默认分支取（与 contents 语义一致）。"""
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({
                "/contents/scripts": [_dir_entry("a.py", "scripts/a.py")]}, recorded))
        r = gclient.get(f"{BASE}/tree?path=scripts")
        assert r.status_code == 200
        url = [c["url"] for c in recorded if "/contents/scripts" in c["url"]][-1]
        assert "ref=" not in url

    def test_path_subdir_big_dir_truncation_envelope(self, gclient, monkeypatch):
        """降级路径同样继承截断口径：达阈值 → truncated=true + warning。"""
        big = [_dir_entry(f"f{i}.py", f"scripts/f{i}.py")
               for i in range(_CONTENTS_TRUNCATION_SUSPECT_THRESHOLD)]
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/contents/scripts": big}))
        body = gclient.get(f"{BASE}/tree?path=scripts&ref=main").json()
        assert body["source"] == "contents-fallback"
        assert body["truncated"] is True
        assert body["count"] == len(body["tree"]) == _CONTENTS_TRUNCATION_SUSPECT_THRESHOLD
        assert "warning" in body

    def test_path_pointing_to_file_explicit_400(self, gclient, monkeypatch):
        """--path 指向文件（contents 返回单文件 dict）→ 显式 400，不产出歧义清单。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({
                "/contents/README.md": {"name": "README.md", "type": "file",
                                        "content": "aGk="}}))
        r = gclient.get(f"{BASE}/tree?path=README.md&ref=main")
        assert r.status_code == 400
        assert "目录" in r.json()["detail"]["message"]

    def test_path_recursive_gitcode_still_400(self, gclient, monkeypatch):
        """--path + depth=recursive（GitCode）→ 维持既有显式 400 语义不变。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req", _routed_req_mock({}))
        r = gclient.get(f"{BASE}/tree?path=scripts&depth=recursive")
        assert r.status_code == 400
        assert "暂不支持递归" in r.json()["detail"]["message"]

    def test_path_recursive_github_prefix_filter(self, gclient, monkeypatch):
        """GitHub 递归树原生能力 + --path → 按前缀过滤（上游原生优先）。"""
        _override_user(f"github:{OWNER}/{REPO}")
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock({
                "/commits/": {"sha": "c1", "commit": {"tree": {"sha": "t1"}, "message": "m"}},
                "/git/trees/": {"sha": "t1", "truncated": False, "tree": [
                    {"path": "scripts/a.py", "type": "blob", "sha": "s1"},
                    {"path": "scripts/sub/b.py", "type": "blob", "sha": "s2"},
                    {"path": "docs/x.md", "type": "blob", "sha": "s3"},
                ]},
            }))
        r = gclient.get(f"{BASE}/tree?path=scripts&depth=recursive&ref=main")
        assert r.status_code == 200
        body = r.json()
        assert body["path"] == "scripts"
        assert {e["path"] for e in body["tree"]} == {"scripts/a.py", "scripts/sub/b.py"}
        assert body["count"] == 2
        assert body["source"] == "recursive-prefix-filter"

    def test_path_recursive_github_pointing_to_file_explicit_400(self, gclient, monkeypatch):
        """S1 契约：GitHub recursive+path 指向**文件** → 400（此前返回 200 空树，与文档矛盾）。

        递归树里 README.md 是 blob、无 `README.md/` 前缀条目；必须与单层 contents
        降级同口径显式 400，不得用空清单伪装成「目录为空」。
        """
        _override_user(f"github:{OWNER}/{REPO}")
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock({
                "/commits/": {"sha": "c1", "commit": {"tree": {"sha": "t1"}, "message": "m"}},
                "/git/trees/": {"sha": "t1", "truncated": False, "tree": [
                    {"path": "README.md", "type": "blob", "sha": "s1"},
                    {"path": "scripts/a.py", "type": "blob", "sha": "s2"},
                ]},
            }))
        r = gclient.get(f"{BASE}/tree?path=README.md&depth=recursive&ref=main")
        assert r.status_code == 400
        assert "目录" in r.json()["detail"]["message"]

    def test_path_recursive_github_missing_prefix_404(self, gclient, monkeypatch):
        """GitHub recursive+path 前缀无命中（不存在路径）→ 404，不得 200 空清单。"""
        _override_user(f"github:{OWNER}/{REPO}")
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock({
                "/commits/": {"sha": "c1", "commit": {"tree": {"sha": "t1"}, "message": "m"}},
                "/git/trees/": {"sha": "t1", "truncated": False, "tree": [
                    {"path": "scripts/a.py", "type": "blob", "sha": "s1"},
                ]},
            }))
        r = gclient.get(f"{BASE}/tree?path=docs&depth=recursive&ref=main")
        assert r.status_code == 404
        assert "path not found" in r.json()["detail"]["message"]

    def test_path_recursive_github_upstream_truncated_warning(self, gclient, monkeypatch):
        """上游递归树 truncated=true → 包络透出 truncated + 递归超限 warning。"""
        _override_user(f"github:{OWNER}/{REPO}")
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock({
                "/commits/": {"sha": "c1", "commit": {"tree": {"sha": "t1"}, "message": "m"}},
                "/git/trees/": {"sha": "t1", "truncated": True, "tree": [
                    {"path": "scripts/a.py", "type": "blob", "sha": "s1"},
                ]},
            }))
        body = gclient.get(f"{BASE}/tree?path=scripts&depth=recursive&ref=main").json()
        assert body["truncated"] is True
        assert "递归树" in body["warning"]

    def test_tree_recursive_without_path_zero_regression(self, gclient, monkeypatch):
        """path 空 + depth=recursive（GitHub）→ 原生递归树原样透传（去重后行为不变）。"""
        _override_user(f"github:{OWNER}/{REPO}")
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock({
                "/commits/": {"sha": "c1", "commit": {"tree": {"sha": "t1"}, "message": "m"}},
                "/git/trees/": {"sha": "t1", "truncated": False, "tree": [
                    {"path": "scripts/a.py", "type": "blob", "sha": "s1"},
                ]},
            }))
        r = gclient.get(f"{BASE}/tree?depth=recursive&ref=main")
        assert r.status_code == 200
        assert r.json()["tree"][0]["path"] == "scripts/a.py"
        assert "count" not in r.json()  # 无 path 时仍是上游原生结构，不套前缀过滤包络

    def test_tree_recursive_empty_ref_resolves_default_branch(self, gclient, monkeypatch):
        """ref 空 + recursive → 先解析默认分支（github_api 族读仓库详情）再取递归树。"""
        _override_user(f"github:{OWNER}/{REPO}")
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._github_req",
            _routed_req_mock({
                f"/repos/{OWNER}/{REPO}": {"default_branch": "trunk"},
                "/commits/": {"sha": "c1", "commit": {"tree": {"sha": "t1"}, "message": "m"}},
                "/git/trees/": {"sha": "t1", "truncated": False, "tree": [
                    {"path": "scripts/a.py", "type": "blob", "sha": "s1"},
                ]},
            }, recorded))
        r = gclient.get(f"{BASE}/tree?depth=recursive")
        assert r.status_code == 200
        assert any("/commits/trunk" in c["url"] for c in recorded)

    def test_tree_without_path_zero_regression(self, gclient, monkeypatch):
        """path 空 → 既有单层树语义零回归（commits 预校验 → git/trees/{sha}）。"""
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({
                "/commits": [{"sha": "c0ffee", "commit": {"tree": {"sha": "tree0f9e8d"}}}],
                "/git/trees/": {"sha": "tree0f9e8d", "tree": [{"path": "x", "type": "blob", "sha": "s"}]},
            }, recorded))
        r = gclient.get(f"{BASE}/tree?ref=main")
        assert r.status_code == 200
        assert "/contents/" not in json.dumps([c["url"] for c in recorded])
        assert any("/git/trees/tree0f9e8d" in c["url"] for c in recorded)


# ===================== Seam A：commits 禁静默空数组 =====================

class TestCommitsNoSilentEmpty:
    def test_ref_param_explicit_400_with_sha_hint(self, gclient, monkeypatch):
        """`ref` 参数 → 400 + --sha 指引，且**不**触达上游（禁止静默回退默认分支）。"""
        recorded = []
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/commits": [{"sha": "c1", "commit": {"message": "m"}}]}, recorded))
        r = gclient.get(f"{BASE}/commits?ref=main")
        assert r.status_code == 400
        msg = r.json()["detail"]["message"]
        assert "ref" in msg and "--sha" in msg
        assert recorded == []  # 显式拒绝发生在请求上游之前

    def test_sha_filter_empty_list_explicit_404(self, gclient, monkeypatch):
        """上游对 sha 返回空列表（ref/sha 不可解析）→ 显式 404 带明因 + --sha 指引。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/commits": []}))
        r = gclient.get(f"{BASE}/commits?sha=ghost-ref")
        assert r.status_code == 404
        msg = r.json()["detail"]["message"]
        assert "ghost-ref" in msg
        assert "--sha" in msg
        assert "空" in msg

    def test_empty_repository_distinguished_from_unresolvable_sha(self, gclient, monkeypatch):
        """默认分支空列表 + 上游无任何分支 → 明示「仓库为空」，不得表述为 sha 未解析。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/commits": [], "/branches": []}))
        r = gclient.get(f"{BASE}/commits")
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert detail["empty_repository"] is True
        assert "仓库为空" in detail["message"]
        assert "sha 解析失败" in detail["message"]  # 明确否定该误判

    def test_branch_without_commits_named_in_message(self, gclient, monkeypatch):
        """有分支但默认分支无提交 → 明因带分支名，且不误称 sha 解析失败。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/commits": [], "/branches": [{"name": "asia"}]}))
        r = gclient.get(f"{BASE}/commits")
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert "empty_repository" not in detail
        assert "asia" in detail["message"]
        assert "--sha" in detail["message"]

    def test_branch_probe_failure_keeps_empty_list_error(self, gclient, monkeypatch):
        """归因探测（/branches）自身失败 → 仍返回空列表 404 主错误，不把探测错误抛给调用方。"""
        def _fake_req(method, url, token="", body=None):
            if "/branches" in url:
                raise UpstreamAPIError(method, url, 403, '{"message":"forbidden"}')
            return []
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
        r = gclient.get(f"{BASE}/commits")
        assert r.status_code == 404
        assert "空提交列表" in r.json()["detail"]["message"]

    def test_nonempty_commits_passthrough(self, gclient, monkeypatch):
        """正常提交列表透传零回归。"""
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._req",
            _routed_req_mock({"/commits": [{"sha": "c1", "commit": {"message": "m"}}]}))
        r = gclient.get(f"{BASE}/commits?sha=main")
        assert r.status_code == 200
        assert r.json()[0]["sha"] == "c1"

    def test_nonexistent_sha_upstream_404_passthrough(self, gclient, monkeypatch):
        """上游 404 → 透传 404（#549 语义），非静默空数组。"""
        def _fake_req(method, url, token="", body=None):
            raise UpstreamAPIError(method, url, 404, '{"message":"branch or tag or commit not found"}')
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
        r = gclient.get(f"{BASE}/commits?sha=no-such-ref")
        assert r.status_code == 404
        assert "not found" in r.json()["detail"]["message"]