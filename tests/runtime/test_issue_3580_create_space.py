from __future__ import annotations

import pytest

from src.domains.mgmt.routes.repos import _owner_from_full_name, _valid_space_path
from src.domains.mgmt.vcs import GitLabProvider


class _FakeHttp:
    def __init__(self, namespaces=None, groups=None, create_response=None,
                 group_by_path=None):
        self.calls: list = []
        self.namespaces = namespaces if namespaces is not None else []
        self.groups = groups if groups is not None else []
        self.group_by_path = group_by_path or {}
        self.create_response = create_response or {"id": 1, "full_name": "grp/sub/proj"}

    def __call__(self, method, path, token, data=None):
        self.calls.append((method, path, data))
        if path.startswith("/groups/"):
            import urllib.parse as _up

            return self.group_by_path.get(_up.unquote(path[len("/groups/"):]), {})
        if path.startswith("/groups"):
            return self.groups
        if path.startswith("/namespaces"):
            return self.namespaces
        return self.create_response


def _provider(fake: _FakeHttp) -> GitLabProvider:
    p = GitLabProvider()
    p._http = fake
    return p


def test_create_repo_resolves_namespace_for_subgroup():
    fake = _FakeHttp(namespaces=[{"id": 7, "full_path": "grp", "kind": "group"}],
                     group_by_path={"grp/sub": {"id": 42, "full_path": "grp/sub"}})
    out = _provider(fake).create_repo("tok", "proj", owner="grp/sub", private=True)
    assert out["full_name"] == "grp/sub/proj"
    paths = [c[1] for c in fake.calls]
    assert paths[0] == "/groups/grp%2Fsub"
    assert not any(str(p).startswith("/namespaces") for p in paths)
    post = [c for c in fake.calls if c[0] == "POST"][-1]
    assert post[1] == "/projects"
    assert post[2]["namespace_id"] == 42
    assert post[2]["visibility"] == "private"
    assert post[2]["initialize_with_readme"] is True


def test_list_and_resolve_share_one_source_of_truth():
    spaces = [{"id": 1, "full_path": "grp", "name": "GRP"},
              {"id": 2, "full_path": "grp/sub", "name": "SUB"}]
    fake = _FakeHttp(groups=spaces,
                     group_by_path={s["full_path"]: {"id": s["id"], "full_path": s["full_path"]}
                                    for s in spaces})
    p = _provider(fake)
    listed = [x["path"] for x in p.list_create_spaces("tok")]
    assert listed == ["grp", "grp/sub"]
    for path in listed:
        ns = p.resolve_namespace("tok", path)
        assert ns and ns["path"] == path and ns["id"]


def test_create_repo_without_owner_keeps_personal_path():
    fake = _FakeHttp()
    _provider(fake).create_repo("tok", "proj")
    assert all(not str(c[1]).startswith("/namespaces") for c in fake.calls)
    assert "namespace_id" not in [c for c in fake.calls if c[0] == "POST"][-1][2]


def test_create_repo_unknown_namespace_fails_loudly():
    fake = _FakeHttp(namespaces=[])
    out = _provider(fake).create_repo("tok", "proj", owner="grp/nope")
    assert "error" in out and "grp/nope" in out["error"]
    assert all(c[0] != "POST" for c in fake.calls)


def test_list_create_spaces_returns_full_paths():
    fake = _FakeHttp(groups=[{"id": 1, "full_path": "grp", "name": "GRP"},
                             {"id": 2, "full_path": "grp/sub", "name": "SUB"}])
    spaces = _provider(fake).list_create_spaces("tok")
    assert [s["path"] for s in spaces] == ["grp", "grp/sub"]

    fake_bad = _FakeHttp()
    fake_bad.__call__ = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    assert _provider(fake_bad).list_create_spaces("tok") == []


def test_space_path_validation():
    for good in ("grp", "grp/sub", "grp-a/sub_1.2"):
        assert _valid_space_path(good) is True
    for bad in ("", "/grp", "grp/", "grp//sub", "grp/../sub", "grp/./sub", "gr p/sub"):
        assert _valid_space_path(bad) is False


def test_owner_from_full_name_keeps_subgroup_path():
    assert _owner_from_full_name("grp/sub/proj") == "grp/sub"
    assert _owner_from_full_name("owner/repo") == "owner"
    assert _owner_from_full_name("bare") == ""

def test_upstream_rejection_becomes_error_dict_not_exception(monkeypatch):
    prov = _provider(_FakeHttp())

    def boom(*a, **k):
        raise RuntimeError('GitLab API POST /projects failed (400): Bad Request | '
                           '{"message":{"namespace":["is not valid"]}}')

    monkeypatch.setattr(prov, "_http", boom)
    out = prov.create_repo("tok", "demo")
    assert out.get("error")
    assert "is not valid" in out["error"] or "上游拒绝" in out["error"]


def test_check_name_reads_gitlab_username_field(monkeypatch):
    import src.domains.mgmt.routes.repos as R

    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "tok")

    class _Prov:
        def verify_token(self, token):
            return {"id": 10000001, "username": "account-a"}

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda p: _Prov())
    monkeypatch.setattr(R, "with_oauth_token",
                        lambda user, provider, fn: fn("tok"))

    seen = {}

    class _Client:
        def __init__(self, provider, api_token, login, name):
            seen.update(provider=provider, login=login, name=name)

        def get_repo_info(self):
            return {"error": "HTTP 404"}

    monkeypatch.setattr("src.domains.runtime.public.VcsApiClient", _Client)

    out = R.check_repo_name(name="proj", provider="gitlab", owner="",
                            user={"id": 1, "username": "gvtest"})
    assert out == {"exists": False}
    assert seen["login"] == "account-a"


def test_gitlab_create_repo_normalizes_full_name_and_owner():
    fake = _FakeHttp(create_response={
        "id": 1, "name": "proj", "path": "proj",
        "path_with_namespace": "grp/sub/proj",
        "namespace": {"id": 9, "full_path": "grp/sub", "path": "sub"},
        "web_url": "https://gitlab.com/grp/sub/proj",
    })
    out = _provider(fake).create_repo("tok", "proj")
    assert out["full_name"] == "grp/sub/proj"
    assert out["owner"] == "grp/sub"
    assert out["name"] == "proj"
    assert out["path_with_namespace"] == "grp/sub/proj"


def test_create_repo_auto_init_false_for_template_one_click():
    fake = _FakeHttp(namespaces=[], group_by_path={})
    out = _provider(fake).create_repo("tok", "proj", auto_init=False, default_branch="main")
    assert out["full_name"].endswith("/proj")
    body = [c for c in fake.calls if c[0] == "POST"][-1][2]
    assert body["initialize_with_readme"] is False
    assert body.get("default_branch") == "main"
