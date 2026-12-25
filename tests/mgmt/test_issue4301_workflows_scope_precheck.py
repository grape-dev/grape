import pytest

from src.domains.mgmt.routes.settings import UpdateCredentials, update_credentials
from src.domains.mgmt.user.db import get_credential, set_credential
from src.kernel.session_manager import db, db_lock
from src.kernel.token_resolver import credential_workflows_write

NS = "i4301"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_credentials WHERE CAST(user_id AS CHAR) LIKE ?",
                  (f"{NS}%",))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_credentials WHERE CAST(user_id AS CHAR) LIKE ?",
                  (f"{NS}%",))
        db.commit()


class _FakeProvider:

    def __init__(self, scopes):
        self._scopes = scopes
        self.verify_calls = 0

    def verify_token(self, tok):
        self.verify_calls += 1
        return {"id": f"{NS}ext1", "login": "lg1", "name": "LG"}

    def verify_token_scopes(self, tok):
        info = self.verify_token(tok)
        return info, self._scopes

    def token_expiry(self, tok):
        return {}


@pytest.fixture
def fake_verify(monkeypatch):
    holder = {"provider": _FakeProvider("repo, admin:repo_hook, workflow")}
    monkeypatch.setattr(
        "src.domains.mgmt.vcs.create_provider",
        lambda p: holder["provider"])
    return holder


def _save(platform, value, user_id=f"{NS}u1"):
    body = UpdateCredentials(platform_tokens={platform: value})
    return update_credentials(body, user={"id": user_id, "username": user_id})


class _FakeResp:

    def __init__(self, headers=None, payload=None, status=200):
        self.headers = headers if headers is not None else {}
        self._payload = payload if payload is not None else {"id": f"{NS}ghid", "login": "gh"}
        self.status_code = status

    def json(self):
        return self._payload


def _save_legacy(resp, user_id=f"{NS}u2", monkeypatch=None):

    def _fake_get(url, **kwargs):
        if url == "https://api.github.com/user":
            return resp
        return _FakeResp(payload=[{"id": 1}])

    monkeypatch.setattr("requests.get", _fake_get)
    body = UpdateCredentials(github_token="legacy-token-placeholder")
    return update_credentials(body, user={"id": user_id, "username": user_id})



def test_scope_parse_three_states():
    import src.domains.mgmt.user.repo_manager as rm
    assert rm.workflows_write_from_scopes("repo, admin:repo_hook, workflow") is True
    assert rm.workflows_write_from_scopes("repo, admin:repo_hook") is False
    assert rm.workflows_write_from_scopes(None) is None, "无响应头（细粒度 PAT）= 未知"
    assert rm.workflows_write_from_scopes("") is False


def test_scope_platforms_only_github():
    import src.domains.mgmt.user.repo_manager as rm
    assert rm.workflows_probe_supported("github") is True
    assert rm.workflows_probe_supported("gitcode") is False



def test_blocker_blocks_only_when_explicitly_forbidden():
    import src.domains.mgmt.user.repo_manager as rm
    set_credential(f"{NS}diag", "github_pat", {"token": "t", "login": "l",
                                               "workflows_write": False})
    assert rm.workflows_capability_blocker(f"{NS}diag", "github", True)
    assert not rm.workflows_capability_blocker(f"{NS}diag", "github", False)

    set_credential(f"{NS}ok", "github_pat", {"token": "t", "login": "l",
                                             "workflows_write": True})
    assert not rm.workflows_capability_blocker(f"{NS}ok", "github", True)

    set_credential(f"{NS}unk", "github_pat", {"token": "t", "login": "l"})
    assert not rm.workflows_capability_blocker(f"{NS}unk", "github", True)



def _spec_evt(body: str) -> dict:
    return {
        "type": "issue_opened",
        "repository": "owner/repo",
        "source": "github",
        "repo_key": "github:owner/repo",
        "issue_id": "4301",
        "payload": {"issue": {"number": 4301,
                              "title": "Bug: create GitHub Actions pipeline",
                              "body": body}},
    }


def _bind_repo_user(monkeypatch, user_id=f"{NS}repo"):
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id",
                        lambda rk: user_id)
    return user_id


def test_spec_prompt_injects_blocker_for_workflow_task(monkeypatch):
    from src.kernel import prompt_builder as pb
    uid = _bind_repo_user(monkeypatch)
    set_credential(uid, "github_pat", {"token": "t", "login": "l",
                                       "workflows_write": False})

    prompt = pb.build_devops_agent_prompt(
        _spec_evt("需要新增 .github/workflows/deploy.yml"), [], "", ["issue"],
        agent_type="issue")

    assert "## Spec Stage Capability Blocker (workflows)" in prompt
    assert "缺少 workflow 权限" in prompt
    assert prompt.index("Spec Stage Capability Blocker") < prompt.index("## Role Definition")


def test_spec_prompt_no_blocker_when_credential_has_permission(monkeypatch):
    from src.kernel import prompt_builder as pb
    uid = _bind_repo_user(monkeypatch)
    set_credential(uid, "github_pat", {"token": "t", "login": "l",
                                       "workflows_write": True})
    prompt = pb.build_devops_agent_prompt(
        _spec_evt("需要新增 .github/workflows/deploy.yml"), [], "", ["issue"],
        agent_type="issue")
    assert "Spec Stage Capability Blocker" not in prompt


def test_spec_prompt_no_blocker_when_task_unrelated(monkeypatch):
    from src.kernel import prompt_builder as pb
    uid = _bind_repo_user(monkeypatch)
    set_credential(uid, "github_pat", {"token": "t", "login": "l",
                                       "workflows_write": False})
    prompt = pb.build_devops_agent_prompt(
        _spec_evt("修复 README 排版"), [], "", ["issue"], agent_type="issue")
    assert "Spec Stage Capability Blocker" not in prompt


def test_spec_prompt_no_blocker_for_unknown_or_unbound(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm

    from src.kernel import prompt_builder as pb
    uid = _bind_repo_user(monkeypatch)
    monkeypatch.setattr(rm, "_login_channel_scope", lambda p: "read:user user:email repo")
    set_credential(uid, "github_pat", {"token": "t", "login": "l"})
    assert not pb._build_workflows_blocker_section(
        "github:owner/repo", "issue", ".github/workflows/x.yml")
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id", lambda rk: 0)
    set_credential(f"{NS}repo2", "github_pat", {"token": "t", "login": "l",
                                                "workflows_write": False})
    assert not pb._build_workflows_blocker_section(
        "github:owner/repo", "issue", ".github/workflows/x.yml")


def test_blocker_section_scoped_to_spec_stage_agents(monkeypatch):
    from src.kernel import prompt_builder as pb
    uid = _bind_repo_user(monkeypatch)
    set_credential(uid, "github_pat", {"token": "t", "login": "l",
                                       "workflows_write": False})
    assert not pb._build_workflows_blocker_section(
        "github:owner/repo", "qa", ".github/workflows/x.yml")
    assert not pb._build_workflows_blocker_section(
        "owner/repo", "issue", ".github/workflows/x.yml")
    assert not pb._build_workflows_blocker_section(
        "github:owner/repo", "issue", "")
    assert pb._build_workflows_blocker_section(
        "github:owner/repo", "issue", "path: .github\\workflows\\ci.yml")
