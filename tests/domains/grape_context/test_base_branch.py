from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from src.domains.grape_context.adapters.git_store import GitStoreAdapter
from src.domains.grape_context.core.manifest import empty_manifest
from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import (
    FileSet,
    Manifest,
    ManifestEntry,
    PublishChange,
    TargetConfig,
)
from src.domains.grape_context.kinds.registry import build_default_registry
from src.domains.grape_context.public.service import (
    GrapeContextService,
    normalize_base_branch,
)
from src.domains.grape_context.routes import admin
from src.domains.mgmt.migrations import grape_context_target_base_branch as migration
from src.domains.mgmt.schema_ddl import _GRAPE_CONTEXT_TARGET_DDL


class _Config:
    def __init__(self, base_branch=""):
        self.target = TargetConfig(target_key="gitcode:acme/demo",
                                   enabled=True, base_branch=base_branch)

    def load(self, target_key):
        return self.target if target_key == self.target.target_key else None

    def list_targets(self):
        return [self.target]

    def settings(self):
        return {"git_timeout_seconds": 30}


class _Client:
    def __init__(self, default_branch="main", manifest=None, prs=None, pr_details=None):
        self.default_branch = default_branch
        self.manifest = manifest
        self.prs = prs or []
        self.pr_details = pr_details or {}
        self.refs = []
        self.created_prs = []
        self.merged = []

    def get_default_branch(self):
        return self.default_branch

    def get_file(self, path, ref):
        self.refs.append((path, ref))
        if path.endswith("manifest.json") and self.manifest is not None:
            return {"endpoint": f"/contents/{path}?ref={ref}", "content": self.manifest}
        return {"endpoint": ""}

    def list_prs(self, **kwargs):
        return list(self.prs)

    def get_pr(self, number):
        return self.pr_details.get(number, {"error": "not found"})

    def create_pr(self, title, head, base, body=""):
        self.created_prs.append({"title": title, "head": head, "base": base, "body": body})
        return {"number": 9}

    def merge_pr(self, number):
        self.merged.append(number)
        return {"merged": True}


def _adapter(config=None, client=None):
    adapter = GitStoreAdapter(build_default_registry(), config)
    if client is not None:
        adapter._client = lambda target_key: client
    adapter._token = lambda target_key: "tk"
    return adapter


def test_base_branch_prefers_target_config_then_api_default():
    client = _Client(default_branch="main")
    configured = _adapter(_Config("dev"), client)
    assert configured._base_branch("gitcode:acme/demo", client) == "dev"

    fallback = _adapter(_Config(""), client)
    assert fallback._base_branch("gitcode:acme/demo", client) == "main"

    client.default_branch = ""
    assert fallback._base_branch("gitcode:acme/demo", client) == "main"


def test_load_published_and_manifest_read_configured_base():
    manifest = Manifest(
        schema_version=1,
        entries={"issue-acme-demo-1": ManifestEntry(
            kind="issue", source_ref={}, source_hash="h",
            files={"issue/issue-acme-demo-1/issue.md": "d"},
        )},
    )
    client = _Client(manifest=json.dumps(manifest.to_dict()))
    adapter = _adapter(_Config("dev"), client)
    adapter.load_manifest("gitcode:acme/demo")
    state = adapter.load_published("gitcode:acme/demo")
    assert state is not None
    assert {ref for _path, ref in client.refs} == {"dev"}


def test_find_open_pr_matches_head_and_base():
    adapter = _adapter(_Config("dev"))
    base_pr = {"number": 7, "head": {"ref": "grape-context/dev"},
               "base": {"ref": "main"}}
    client = _Client(prs=[base_pr])
    assert adapter._find_open_pr(client, "grape-context/dev", "dev") is None

    client = _Client(prs=[{"number": 8, "head": {"ref": "grape-context/dev"}}],
                     pr_details={8: {"base": {"ref": "dev"}}})
    found = adapter._find_open_pr(client, "grape-context/dev", "dev")
    assert found and found["number"] == 8

    client = _Client(prs=[{"number": 8, "head": {"ref": "grape-context/dev"},
                           "base": {"ref": "dev"}}])
    assert adapter._find_open_pr(client, "grape-context/dev", "dev")["number"] == 8
    assert adapter._find_open_pr(client, "grape-context/main", "main") is None


def test_rolling_branch_is_derived_from_base():
    assert GitStoreAdapter._rolling_branch("dev") == "grape-context/dev"
    assert GitStoreAdapter._rolling_branch("release/1.0") == "grape-context/release/1.0"


def test_require_base_branch_fails_when_missing():
    adapter = _adapter(_Config("dev"))
    adapter._try_git = lambda args, repo_key, token: SimpleNamespace(
        returncode=0, stdout="", stderr="")
    with pytest.raises(ValidationError, match="base branch does not exist"):
        adapter._require_base_branch("/tmp", "dev", "gitcode:acme/demo", "tk")

    adapter._try_git = lambda args, repo_key, token: SimpleNamespace(
        returncode=0, stdout="sha\trefs/heads/dev\n", stderr="")
    adapter._require_base_branch("/tmp", "dev", "gitcode:acme/demo", "tk")


def test_publish_uses_configured_base_for_fetch_pr_and_confirmation(monkeypatch):
    from src.domains.runtime.engine import repogit

    monkeypatch.setattr(repogit, "clone_url_for", lambda target_key: "https://example.test/r.git")
    manifest = empty_manifest()
    client = _Client(manifest=json.dumps(manifest.to_dict()))
    adapter = _adapter(_Config("dev"), client)
    git_calls = []

    def fake_git(args, repo_key, token):
        git_calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_try_git(args, repo_key, token):
        if args[-1] == "refs/heads/dev":
            return SimpleNamespace(returncode=0, stdout="sha\trefs/heads/dev\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    adapter._git = fake_git
    adapter._try_git = fake_try_git
    change = PublishChange(base_manifest_hash="", files=FileSet(), manifest=manifest)
    adapter.publish("gitcode:acme/demo", change)

    assert any("fetch" in args and args[-1] == "dev" for args in git_calls)
    assert any(args[-1] == "HEAD:refs/heads/grape-context/dev" for args in git_calls)
    assert client.created_prs[-1]["head"] == "grape-context/dev"
    assert client.created_prs[-1]["base"] == "dev"
    assert {ref for _path, ref in client.refs} == {"dev"}


def test_service_update_and_get_target_expose_base_branch():
    class _FakeConfig(_Config):
        def save_target(self, target_key, enabled, sources, base_branch=""):
            self.target = TargetConfig(target_key=target_key, enabled=enabled,
                                       sources=list(sources), base_branch=base_branch)
            return self.target

    config = _FakeConfig()
    kinds = build_default_registry()
    service = GrapeContextService(
        config=config, source=None, extractor=None, store=None, queue=None,
        lock=None, clock=None, kinds=kinds)
    result = service.update_target(
        "gitcode:acme/demo", True,
        [{"short_name": "gh", "provider": "github", "owner": "acme",
          "repo": "demo", "kind": "issue"}],
        base_branch="dev")
    assert result["base_branch"] == "dev"
    assert service.get_target("gitcode:acme/demo")["base_branch"] == "dev"
    omitted = service.update_target(
        "gitcode:acme/demo", True,
        [{"short_name": "gh", "provider": "github", "owner": "acme",
          "repo": "demo", "kind": "issue"}])
    assert omitted["base_branch"] == "dev"
    cleared = service.update_target(
        "gitcode:acme/demo", True,
        [{"short_name": "gh", "provider": "github", "owner": "acme",
          "repo": "demo", "kind": "issue"}],
        base_branch="")
    assert cleared["base_branch"] == ""
    with pytest.raises(ValidationError):
        service.update_target("gitcode:acme/demo", True, [], base_branch="bad..ref")
    with pytest.raises(ValidationError):
        normalize_base_branch("has space")


def test_put_target_route_returns_400_for_invalid_ref(monkeypatch):
    saved = {}

    class _Service:
        def update_target(self, target_key, enabled, sources, base_branch=""):
            saved["base_branch"] = normalize_base_branch(base_branch)
            return {"target_key": target_key, "base_branch": saved["base_branch"]}

    monkeypatch.setattr(admin, "get_service", lambda: _Service())
    monkeypatch.setattr(admin, "_require_target_access", lambda *a, **k: "gitcode:acme/demo")
    monkeypatch.setattr(admin, "_audit", lambda *a, **k: None)

    result = admin.put_target(
        "gitcode:acme/demo", admin.TargetBody(base_branch="dev"), request=None,
        user={"is_platform_admin": True})
    assert result["base_branch"] == "dev"
    assert saved["base_branch"] == "dev"

    with pytest.raises(Exception) as exc:
        admin.put_target(
            "gitcode:acme/demo", admin.TargetBody(base_branch="bad..ref"),
            request=None, user={"is_platform_admin": True})
    assert getattr(exc.value, "status_code", None) == 400


def test_base_branch_migration_old_and_new_tables_idempotent(monkeypatch):
    @contextmanager
    def _lock():
        yield

    def _pair(_domain):
        return conn, _lock()

    monkeypatch.setattr("src.kernel.owner_db.db_pair", _pair)

    old_ddl = _GRAPE_CONTEXT_TARGET_DDL.replace(
        "    base_branch TEXT,\n", "")
    conn = sqlite3.connect(":memory:")
    conn.execute(old_ddl)
    migration.ensure_grape_context_target_base_branch()
    migration.ensure_grape_context_target_base_branch()
    migration.verify_grape_context_target_base_branch()
    cols = [row[1] for row in conn.execute(
        "PRAGMA table_info(grape_t_grape_context_target)").fetchall()]
    assert "base_branch" in cols
    conn.close()

    fresh = sqlite3.connect(":memory:")
    fresh.execute(_GRAPE_CONTEXT_TARGET_DDL)
    cols = [row[1] for row in fresh.execute(
        "PRAGMA table_info(grape_t_grape_context_target)").fetchall()]
    assert "base_branch" in cols
    conn = fresh
    migration.verify_grape_context_target_base_branch()
    fresh.close()


def test_base_branch_migration_post_check_rejects_missing_column(monkeypatch):
    @contextmanager
    def _lock():
        yield

    conn = sqlite3.connect(":memory:")
    old_ddl = _GRAPE_CONTEXT_TARGET_DDL.replace(
        "    base_branch TEXT,\n", "")
    conn.execute(old_ddl)
    monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda _domain: (conn, _lock()))

    with pytest.raises(RuntimeError, match="base_branch missing"):
        migration.verify_grape_context_target_base_branch()
    conn.close()
