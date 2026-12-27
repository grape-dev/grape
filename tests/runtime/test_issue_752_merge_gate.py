import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import _deny_takeover_mutations
from src.api.main import app
from src.api.merge_gate import (run_merge_gate, run_post_merge_gate, scan_patch,
                                scan_pull_files, scan_text)

UID = 98752
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_752"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    from src.kernel.session_manager import db
    try:
        db.execute("DELETE FROM grape_t_merge_gate_log")
        db.commit()
    except Exception:
        pass
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "merge_gate_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s752",
        "repo_key": f"gitcode:{OWNER}/{REPO}"}
    app.dependency_overrides[_deny_takeover_mutations] = lambda: None
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.runtime.vcs.providers.gitcode.user_token",
                        lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _merge(client, number=9, **payload):
    return client.put(f"/api/git-repo/{OWNER}/{REPO}/pulls/{number}/merge", json=payload or None)



def test_scan_text_hard_hits():
    text = "line1\n<<<<<<< HEAD\nold\n=======\nnew\n>>>>>>> dev\nline2\n"
    r = scan_text(text)
    assert r["hard"] == 2
    assert r["soft"] == 1


def test_scan_text_soft_only_not_hard():
    r = scan_text("Title\n=======\nbody")
    assert r["hard"] == 0
    assert r["soft"] == 1


def test_scan_text_inline_mentions_not_hits():
    text = "scan for >>>>>>> markers, see docs\nrun `=======` check\nsee <<<<<<< inline >>>>>>> mention"
    r = scan_text(text)
    assert r["hard"] == 0
    assert r["soft"] == 0


def test_scan_text_start_marker_no_label():
    r = scan_text("a\n<<<<<<<\nb\n>>>>>>>\n")
    assert r["hard"] == 2


def test_scan_patch_only_added_lines():
    patch = ("@@ -1,3 +1,4 @@\n"
             "-<<<<<<< HEAD\n"
             "+<<<<<<< HEAD\n"
             "+=======\n"
             "+>>>>>>> dev\n"
             " context\n")
    r = scan_patch(patch)
    assert r["hard"] == 2
    assert r["soft"] == 1


def test_scan_pull_files_aggregates():
    files = [
        {"filename": "a.md", "patch": "+<<<<<<< HEAD\n+x\n"},
        {"filename": "b.md", "patch": "+=======\n"},
        {"filename": "bin.dat", "patch": None},
        {"filename": "c.md", "patch": "+++ c.md\n@@\n+ok\n"},
    ]
    r = scan_pull_files(files)
    assert r["hard_hits"] == {"a.md": 1}
    assert r["soft_hits"] == {"b.md": 1}



def _fake_req_dispatch(files_payload, merge_payload=None, get_error=None,
                       post_files=None, pull_detail=None, pages=None):
    def _req(method, url, token="", body=None):
        if "/files" in url:
            if get_error:
                raise get_error
            if pages is not None:
                page = 1
                if "page=" in url:
                    page = int(url.split("page=")[1].split("&")[0])
                return pages[page - 1] if page <= len(pages) else []
            return files_payload
        if url.endswith("/merge"):
            return merge_payload or {"merged": True, "sha": "sha752"}
        if "/compare/" in url:
            return {"files": post_files if post_files is not None else (files_payload or [])}
        if "/commits/" in url:
            return {"files": post_files if post_files is not None else (files_payload or [])}
        if "/commits" in url:
            return [{"sha": "tip752"}]
        return pull_detail or {
            "base": {"ref": "main", "sha": "base0"},
            "head": {"ref": "feat/issue-752", "sha": "head0"},
            "mergeable": True,
            "can_merge_check": True,
            "mergeable_state": {
                "approval_reviewers_required_passed": True,
                "merge_request_switch": {"approval_required_reviewers_count": 0},
            },
            "approval_reviewers": [],
        }
    return _req


def _gate_rows(number=9):
    from src.kernel.session_manager import db
    c = db.cursor()
    c.execute("SELECT phase, decision, hits_json FROM grape_t_merge_gate_log "
              "WHERE pr_number=? ORDER BY rowid", (number,))
    return c.fetchall()


def test_merge_blocked_on_hard_hit(monkeypatch, _client):
    files = [{"filename": "runbook.md",
              "patch": "@@\n+<<<<<<< HEAD\n+step\n+=======\n+step2\n+>>>>>>> dev\n"}]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req_dispatch(files))
    r = _merge(_client, number=91)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "conflict-marker gate" in detail["message"]
    assert detail["gate"]["hard_hits"] == {"runbook.md": 2}
    rows = _gate_rows(91)
    assert rows and rows[0][0] == "pre_merge" and rows[0][1] == "blocked"
    assert "runbook.md" in rows[0][2]
    assert len(rows) == 1


def test_merge_soft_hit_warns_and_passes(monkeypatch, _client):
    files = [{"filename": "doc.md", "patch": "@@\n+Title\n+=======\n"}]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req_dispatch(files))
    r = _merge(_client, number=92)
    assert r.status_code == 200
    rows = _gate_rows(92)
    assert [(x[0], x[1]) for x in rows
            if x[0] in ("pre_merge", "post_merge")] == [("pre_merge", "warned"),
                                                        ("post_merge", "alarmed")]


def test_merge_clean_pr_passes(monkeypatch, _client):
    files = [{"filename": "code.py", "patch": "@@\n+print('ok')\n"}]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req_dispatch(files))
    r = _merge(_client, number=93)
    assert r.status_code == 200
    body = r.json()
    assert body["merged"] is True and body["sha"] == "sha752"
    assert body["landed_sha"] == "sha752"
    rows = _gate_rows(93)
    assert [(x[0], x[1]) for x in rows
            if x[0] in ("pre_merge", "post_merge")] == [("pre_merge", "passed"),
                                                        ("post_merge", "passed")]


def test_merge_gate_fail_open_on_scan_error(monkeypatch, _client):
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_req_dispatch(None, get_error=RuntimeError("scan net down")))
    r = _merge(_client, number=94)
    assert r.status_code == 200
    rows = _gate_rows(94)
    decisions = [x[1] for x in rows]
    assert decisions[0] == "error"


def test_run_merge_gate_unit(monkeypatch):
    monkeypatch.setattr("src.api.git_repo_api._vcs_req",
                        lambda p, m, u, t: [{"filename": "f.py", "patch": "+>>>>>>> x\n"}])
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda p, m, u, t: [{"filename": "f.py", "patch": "+>>>>>>> x\n"}])
    g = run_merge_gate(OWNER, REPO, 7, "gitcode", BOT)
    assert g["decision"] == "blocked" and g["hard_hits"] == {"f.py": 1}

    monkeypatch.setattr("src.api.git_repo_api._vcs_req",
                        lambda p, m, u, t: [{"filename": "f.py", "patch": "+=======\n"}])
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda p, m, u, t: [{"filename": "f.py", "patch": "+=======\n"}])
    g = run_merge_gate(OWNER, REPO, 7, "gitcode", BOT)
    assert g["decision"] == "warned" and g["soft_hits"] == {"f.py": 1}

    monkeypatch.setattr("src.api.git_repo_api._vcs_req", lambda p, m, u, t: [])
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda p, m, u, t: [])
    assert run_merge_gate(OWNER, REPO, 7, "gitcode", BOT)["decision"] == "passed"


def test_run_merge_gate_paginates_over_100_files(monkeypatch):
    page1 = [{"filename": f"f{i}.md", "patch": "@@\n+ok\n"} for i in range(100)]
    page2 = [{"filename": "runbook.md", "patch": "@@\n+>>>>>>> dev\n"}]
    calls = []

    def _fake(p, m, u, t):
        import re as _re
        calls.append(u)
        m_ = _re.search(r"[?&]page=(\d+)", u)
        page = int(m_.group(1)) if m_ else 1
        if page == 1:
            return page1
        if page == 2:
            return page2
        return []

    monkeypatch.setattr("src.api.git_repo_api._vcs_req", _fake)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake)
    g = run_merge_gate(OWNER, REPO, 7, "gitcode", BOT)
    assert g["decision"] == "blocked" and g["hard_hits"] == {"runbook.md": 1}
    assert len(calls) == 2


def test_run_post_merge_gate_scans_base_compare(monkeypatch):
    def _fake(p, m, u, t):
        if "/commits" in u and "sha=" in u:
            return [{"sha": "tip9"}]
        if "/compare/" in u:
            assert "base0...tip9" in u
            return {"files": [{"filename": "b.md", "patch": "+=======\n"}]}
        return {}

    monkeypatch.setattr("src.api.git_repo_api._vcs_req", _fake)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake)
    g = run_post_merge_gate(OWNER, REPO, 7, "gitcode", BOT, "main", "base0", "sha752")
    assert g["decision"] == "warned" and g["soft_hits"] == {"b.md": 1}


def test_run_post_merge_gate_fallback_merge_commit(monkeypatch):
    def _fake(p, m, u, t):
        if "/commits/" in u:
            assert u.endswith("/commits/sha752")
            return {"files": [{"filename": "m.py", "patch": "+>>>>>>> d\n"}]}
        return {}

    monkeypatch.setattr("src.api.git_repo_api._vcs_req", _fake)
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _fake)
    g = run_post_merge_gate(OWNER, REPO, 7, "gitcode", BOT, "", "", "sha752")
    assert g["decision"] == "blocked" and g["hard_hits"] == {"m.py": 1}


def test_merge_post_merge_bypass_residue_alarm(monkeypatch, _client):
    files = [{"filename": "code.py", "patch": "@@\n+print('ok')\n"}]
    bypass = [{"filename": "base_file.md",
               "patch": "@@\n+<<<<<<< HEAD\n+x\n+>>>>>>> dev\n"}]
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req",
                        _fake_req_dispatch(files, post_files=bypass))
    r = _merge(_client, number=96)
    assert r.status_code == 200
    rows = _gate_rows(96)
    assert [(x[0], x[1]) for x in rows
            if x[0] in ("pre_merge", "post_merge")] == [("pre_merge", "passed"),
                                                        ("post_merge", "alarmed")]
    _post_row = [x for x in rows if x[0] == "post_merge"][0]
    assert "base_file.md" in _post_row[2]


def test_record_gate_log_best_effort():
    from src.api import merge_gate
    merge_gate.record_gate_log("o/hello", 95, "pre_merge", "passed", {})
    rows = _gate_rows(95)
    assert rows and rows[-1][1] == "passed"
