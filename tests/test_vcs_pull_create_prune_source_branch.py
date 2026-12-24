from __future__ import annotations

import re
from pathlib import Path

from src.domains.runtime.vcs.providers import gitcode, gitee, gitlab, github

CTX = {"owner_repo": "owner/repo"}


def _neutral(**extra):
    base = {"title": "T", "head": "feat/x", "base": "main", "body": "B",
            "related_issue_nums": [], "auto_close_issues": False}
    base.update(extra)
    return base


class TestPruneSourceBranchRules:
    def test_model_accepts_field(self):
        from src.api.git_repo_api import PRCreateBody
        body = PRCreateBody(title="T", head="feat/x", base="main", prune_source_branch=True)
        assert body.prune_source_branch is True
        assert PRCreateBody().prune_source_branch is False

    def test_gitcode_keeps_field_true_and_false(self):
        assert gitcode.translate("pulls", "create", _neutral(prune_source_branch=True), CTX)["prune_source_branch"] is True
        assert gitcode.translate("pulls", "create", _neutral(prune_source_branch=False), CTX)["prune_source_branch"] is False

    def test_github_drops_field(self):
        for value in (True, False):
            payload = github.translate("pulls", "create", _neutral(prune_source_branch=value), CTX)
            assert "prune_source_branch" not in payload, payload

    def test_gitee_and_gitlab_drop_field(self):
        for mod in (gitee, gitlab):
            payload = mod.translate("pulls", "create", _neutral(prune_source_branch=True), CTX)
            assert "prune_source_branch" not in payload, (mod.__name__, payload)

    def test_github_still_emits_its_own_fields(self):
        payload = github.translate("pulls", "create",
                                   _neutral(related_issue_nums=[12], prune_source_branch=True), CTX)
        assert "prune_source_branch" not in payload
        assert "#12" in payload.get("body", "")
        closed = github.translate("pulls", "create",
                                  _neutral(related_issue_nums=[12], auto_close_issues=True,
                                           prune_source_branch=True), CTX)
        assert "Closes #12" in closed.get("body", "")
        assert "prune_source_branch" not in closed

    def test_endpoint_passes_field_to_gitcode(self):
        import json as _json
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import get_current_user_or_api_key

        recorded = []

        def _fake_req(method, url, token="", body=None):
            recorded.append({"method": method, "url": url, "body": body})
            return {"ok": True, "title": "t", "number": 1, "echo": {}}

        import src.domains.mgmt.user.repo_manager as rm
        orig_req = rm._req
        rm._req = _fake_req
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "id": 98701, "username": "tester", "auth_type": "session_token",
            "agent_type": "vod", "user_id": 0, "session_key": "s1",
            "repo_key": "gitcode:o/hello"}
        try:
            import src.domains.mgmt.user.db as udb
            orig_gt = udb.get_gitcode_token
            udb.get_gitcode_token = lambda *a, **k: "bot_tok"
            try:
                client = TestClient(app)
                r = client.post("/api/git-repo/o/hello/pulls",
                                json={"title": "T", "head": "feat/x", "base": "main",
                                      "prune_source_branch": True})
                assert r.status_code == 200, r.text
                body = [c["body"] for c in recorded if c["method"] == "POST" and "/pulls" in c["url"]][-1]
                assert body.get("prune_source_branch") is True, body
                r2 = client.post("/api/git-repo/o/hello/pulls",
                                 json={"title": "T2", "head": "feat/y", "base": "main"})
                assert r2.status_code == 200, r2.text
                body2 = [c["body"] for c in recorded if c["method"] == "POST" and "/pulls" in c["url"]][-1]
                assert body2.get("prune_source_branch") is False, body2
            finally:
                udb.get_gitcode_token = orig_gt
        finally:
            rm._req = orig_req
            app.dependency_overrides.clear()

    def test_neutral_dict_carries_field(self):
        src = Path("src/api/git_repo_api.py").read_text(encoding="utf-8")
        blocks = [m.group(1) for m in re.finditer(r"neutral = \{(.*?)\n    \}", src, re.S)]
        assert blocks, "create_pull 的 neutral 字典结构变化，请同步本看护用例"
        pull_blocks = [b for b in blocks if "auto_close_issues" in b]
        assert len(pull_blocks) == 1, f"neutral 字面量定位失败：命中 {len(pull_blocks)} 份"
        assert "prune_source_branch" in pull_blocks[0], "neutral 缺少 prune_source_branch，字段会被丢弃"
