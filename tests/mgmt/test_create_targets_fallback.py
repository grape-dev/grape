import pytest

from src.domains.mgmt.vcs import namespaces as vns
from src.domains.mgmt.user.namespaces import NamespaceRef


class _FakeProvider:
    def __init__(self, spaces):
        self._spaces = spaces

    def get_user_login(self, token):
        return "me"

    def list_create_spaces(self, token):
        return list(self._spaces)


def _patch_provider(monkeypatch, spaces):
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                        lambda p: _FakeProvider(spaces))


def _patch_registry(monkeypatch, refs=None, boom=False):
    def _list(provider, token, account):
        if boom:
            raise RuntimeError("registry down")
        return refs or []

    monkeypatch.setattr("src.domains.mgmt.user.namespaces.list_namespaces", _list)


def test_adapter_spaces_win_without_registry(monkeypatch):
    _patch_provider(monkeypatch, [{"path": "grp", "name": "GRP", "kind": "group"}])

    def _boom(*a, **k):
        raise AssertionError("适配器有数据时不应调用注册表")

    monkeypatch.setattr("src.domains.mgmt.user.namespaces.list_namespaces", _boom)
    out = vns._collect("gitlab", "tok")
    assert out["spaces"] == [{"path": "grp", "name": "GRP", "kind": "group"}]
    assert out["personal_login"] == "me"


def test_empty_adapter_falls_back_to_registry(monkeypatch):
    _patch_provider(monkeypatch, [])
    _patch_registry(monkeypatch, refs=[
        NamespaceRef(provider="github", path="acme", name="Acme", kind="org"),
    ])
    out = vns._collect("github", "tok")
    assert out["spaces"] == [{"path": "acme", "name": "Acme", "kind": "org"}]


def test_registry_failure_degrades_to_personal_only(monkeypatch):
    _patch_provider(monkeypatch, [])
    _patch_registry(monkeypatch, boom=True)
    out = vns._collect("gitcode", "tok")
    assert out["spaces"] == []
    assert out["provider"] == "gitcode"

def test_personal_namespace_not_duplicated(monkeypatch):
    _patch_provider(monkeypatch, [])
    _patch_registry(monkeypatch, refs=[
        NamespaceRef(provider="gitcode", path="me", name="me", kind="personal"),
        NamespaceRef(provider="gitcode", path="org-a", name="org-a", kind="org"),
    ])
    out = vns._collect("gitcode", "tok")
    assert [s["path"] for s in out["spaces"]] == ["org-a"]
