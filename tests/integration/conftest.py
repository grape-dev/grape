from __future__ import annotations

import itertools
import sqlite3
import sys

import pytest

E2E_OWNER_ID = 22153
E2E_OWNER_NAME = "issue2153-owner"
E2E_BOT_TOKEN = "issue2153-bot-token"
ORG_ISSUE_NUMBER = 21530

_SQLITE_PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA busy_timeout=5000",
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
)


def _iter_src_modules():
    for name, mod in list(sys.modules.items()):
        if name == "src" or name.startswith("src."):
            yield name, mod


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    import src.kernel.session_manager as sm

    base_path = sm._db_path
    db_path = str(tmp_path / "integration.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", db_path)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "sqlite")

    old_db = sm.db
    old_path = sm._db_path
    new_db = sqlite3.connect(db_path, check_same_thread=False)
    snapshot = sqlite3.connect(base_path)
    try:
        snapshot.backup(new_db)
    finally:
        snapshot.close()
    for pragma in _SQLITE_PRAGMAS:
        new_db.execute(pragma)
    try:
        from src.kernel.db import SchemaSQLiteDB, schema_mode_enabled

        if schema_mode_enabled():
            new_db = SchemaSQLiteDB(new_db)
    except Exception:
        pass

    sm.db = new_db
    sm._db_path = db_path
    for _name, mod in _iter_src_modules():
        if getattr(mod, "db", None) is old_db:
            mod.db = new_db

    tables = {
        row[0]
        for row in new_db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "managed_repos" not in tables or "organization" not in tables:
        from src.domains.mgmt.user import db as user_db_init

        user_db_init.init_db()
        from src.api import db_setup

        db_setup.init_database()

    try:
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache

        invalidate_scene_cache()
    except Exception:
        pass

    try:
        yield new_db
    finally:
        for _name, mod in _iter_src_modules():
            if getattr(mod, "db", None) is new_db:
                mod.db = old_db
        sm.db = old_db
        sm._db_path = old_path
        try:
            new_db.close()
        except Exception:
            pass


class OrgE2E:

    def __init__(self, client, db, create_repo_state, created_child_issues):
        self.client = client
        self.db = db
        self._create_repo_state = create_repo_state
        self.created_child_issues = created_child_issues
        self.org_id = 0
        self.org_repo_key = ""
        self.org_scene_id = ""

    def create_org(self, slug: str) -> dict:
        resp = self.client.post(
            "/api/orgs",
            json={"name": slug, "slug": slug, "description": "issue2153 e2e"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        self.org_id = str(body["id"])
        assert body["provision_status"] == "ready", body
        self.org_repo_key = body["org_repo_key"]
        self.org_scene_id = body["org_scene_id"]
        assert self.org_repo_key.startswith("gitcode:"), body
        assert self.org_scene_id, body
        assert self.org_repo_key in self._create_repo_state["repo_keys"]
        return body

    def link_target_repo(self, repo_key: str, scene_id: str) -> dict:
        from src.domains.mgmt.user.db import add_managed_repo
        from src.kernel.repo_key import parse_repo_key
        from src.kernel.session_manager import db_lock

        _, owner, name = parse_repo_key(repo_key)
        assert add_managed_repo(repo_key, owner, name, webhook_id=100, dev_scene=scene_id)
        with db_lock:
            c = self.db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active) VALUES (?,?,?,'[]',1)",
                (scene_id, scene_id, repo_key),
            )
            c.execute("UPDATE managed_repos SET dev_scene=? WHERE repo_key=?",
                      (scene_id, repo_key))
            self.db.commit()

        resp = self.client.post(
            f"/api/orgs/{self.org_id}/repos",
            json={"repo_key": repo_key},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["org_id"] == self.org_id, resp.text
        return resp.json()

    def list_org_repos(self) -> list[dict]:
        resp = self.client.get(f"/api/orgs/{self.org_id}/repos")
        assert resp.status_code == 200, resp.text
        return resp.json()["repos"]

    def create_org_issue(self, *, number: int = ORG_ISSUE_NUMBER,
                         title: str = "组织需求：统一登录改造",
                         description: str = "落地到两个目标仓库") -> int:
        from src.kernel.session_manager import db_lock

        with db_lock:
            c = self.db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
                "task_description, status, scene_id, stage) "
                "VALUES (?,?,?,?,?,?,'active',?,'issue')",
                (E2E_OWNER_ID, E2E_OWNER_NAME, self.org_repo_key, number,
                 title, description, self.org_scene_id),
            )
            self.db.commit()
        return number

    def dispatch(self, targets, *, org_issue_number: int = ORG_ISSUE_NUMBER,
                 title: str = "统一登录改造", description: str = "仅改造登录与鉴权模块"):
        return self.client.post(
            f"/api/orgs/{self.org_id}/dispatches",
            json={
                "org_issue_number": org_issue_number,
                "targets": list(targets),
                "context": {"goal": "mvp"},
                "title": title,
                "description": description,
                "scene_id": self.org_scene_id,
            },
        )

    def dispatch_detail(self, dispatch_id: int) -> dict:
        resp = self.client.get(f"/api/orgs/{self.org_id}/dispatches/{dispatch_id}")
        assert resp.status_code == 200, resp.text
        return resp.json()

    def complete_child_issue(self, repo_key: str, issue_number: int) -> None:
        from src.domains.runtime.issues_center import confirm_issue_done

        changed = confirm_issue_done(repo_key, issue_number, confirmed_by="e2e_test")
        assert changed == 1, f"child issue {repo_key}#{issue_number} not completed"

    def sweep(self) -> None:
        from src.domains.mgmt import org_dispatch

        org_dispatch.sweep_once()

    def child_issue_rows(self, repo_key: str) -> list[tuple]:
        from src.kernel.session_manager import db_lock

        with db_lock:
            c = self.db.cursor()
            return c.execute(
                "SELECT issue_number, status, stage FROM issue WHERE repo_key=? "
                "ORDER BY issue_number",
                (repo_key,),
            ).fetchall()


@pytest.fixture
def org_e2e(isolated_db, monkeypatch):
    from fastapi.testclient import TestClient

    from src.domains.runtime import issues_center
    from src.api.deps import get_current_user_or_api_key
    from src.api.main import app
    from src.domains.mgmt import org_provision
    from src.domains.mgmt.routes import org_repos as org_repos_route
    from src.domains.mgmt.routes import orgs as orgs_route
    from src.domains.mgmt.user import db as user_db

    create_state = {"repo_keys": []}

    def _fake_create_new_repo(body, owner_user):
        full_name = f"{E2E_OWNER_NAME}-org/{body.name}"
        from src.kernel.repo_key import to_repo_key

        repo_key = to_repo_key(full_name, provider="gitcode")
        create_state["repo_keys"].append(repo_key)
        return {"full_name": full_name, "provider": "gitcode",
                "owner": E2E_OWNER_NAME + "-org", "name": body.name, "hosted": False}

    def _fake_host_repo(body, user, request=None, provider=""):
        from src.domains.mgmt.user.db import add_managed_repo
        from src.kernel.repo_key import parse_repo_key, to_repo_key

        repo_key = to_repo_key(body.full_name, provider=provider or "gitcode")
        _, owner, name = parse_repo_key(repo_key)
        add_managed_repo(repo_key, owner, name, webhook_id=4242, org_id=user.get("org_id", 0))
        return {"message": "hosted", "webhook_id": 4242}

    monkeypatch.setattr(org_provision, "create_new_repo", _fake_create_new_repo)
    monkeypatch.setattr(org_provision, "host_repo", _fake_host_repo)
    monkeypatch.setattr(org_provision, "_ensure_org_repo_branches",
                        lambda org, repo_key, **kwargs: None)
    monkeypatch.setattr(orgs_route, "start_provision", org_provision.provision_org)
    monkeypatch.setattr(org_repos_route, "_require_repo_maintainer", lambda user, repo_key: None)

    monkeypatch.setattr(user_db, "get_gitcode_token", lambda repo_key="", user_id=0: E2E_BOT_TOKEN)
    monkeypatch.setattr(user_db, "get_github_token", lambda repo_key="", user_id=0: E2E_BOT_TOKEN)
    monkeypatch.setattr(user_db, "get_repo_bot_token", lambda repo_key="": E2E_BOT_TOKEN)

    child_seq = itertools.count(90001)
    created_child_issues: list[tuple[str, int]] = []

    def _fake_find_open_issue(*args, **kwargs):
        return None

    def _fake_post_gitcode_issue(api_token, owner, repo, title, body_text="", assignee=""):
        number = next(child_seq)
        created_child_issues.append((f"gitcode:{owner}/{repo}", number))
        return {"number": number}

    monkeypatch.setattr(issues_center, "_find_open_issue_by_title", _fake_find_open_issue)
    monkeypatch.setattr(issues_center, "_post_gitcode_issue", _fake_post_gitcode_issue)
    monkeypatch.setattr(issues_center, "_attach_list", lambda *a, **kw: [])

    from src.domains.runtime.vcs.api_client import VcsApiClient

    def _fake_vcs_create_issue(self, title, body="", assignee=""):
        number = next(child_seq)
        created_child_issues.append((f"{self.provider}:{self.owner}/{self.repo}", number))
        return {"number": number, "title": title}

    monkeypatch.setattr(VcsApiClient, "create_issue", _fake_vcs_create_issue)

    def _fake_create_issue_unified(api_token, provider, owner, repo, title,
                                   body="", assignee="", **kwargs):
        number = next(child_seq)
        created_child_issues.append((f"{provider}:{owner}/{repo}", number))
        return {"number": number, "title": title}

    monkeypatch.setattr(issues_center, "_create_issue_unified",
                        _fake_create_issue_unified)

    def _fake_run_pipeline(*args, **kwargs):
        return {"ok": True, "seq": 0}

    import importlib
    _event_pipeline = importlib.import_module(
        "src.domains.runtime.pipeline.event_pipeline")
    monkeypatch.setattr(_event_pipeline, "run_pipeline", _fake_run_pipeline)
    try:
        from src.domains.runtime.routes import webhook as webhook_route

        monkeypatch.setattr(webhook_route, "run_pipeline", _fake_run_pipeline)
    except Exception:
        pass
    try:
        from src.domains.runtime.vcs.api_client import VcsApiClient

        monkeypatch.setattr(
            VcsApiClient, "post_issue_comment", lambda self, num, body: {"ok": True})
    except Exception:
        pass
    try:
        from src.domains.runtime.project_info import builder as project_info_builder

        monkeypatch.setattr(
            project_info_builder, "maybe_refresh_project_info", lambda *a, **kw: None
        )
    except Exception:
        pass

    def _fake_user():
        return {"id": E2E_OWNER_ID, "username": E2E_OWNER_NAME, "auth_type": "jwt"}

    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    client = TestClient(app)

    harness = OrgE2E(client, isolated_db, create_state, created_child_issues)
    try:
        yield harness
    finally:
        app.dependency_overrides.clear()
