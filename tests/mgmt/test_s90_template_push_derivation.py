import pytest


def _push(template, provider="gitcode", monkeypatch=None, calls=None):
    from src.domains.mgmt.user import repo_manager as rm
    monkeypatch.setattr(rm, "_run_git", lambda *a, **k: calls.append(a[0]) or "")
    monkeypatch.setattr(rm, "_run_git_has_origin", lambda w: False)
    monkeypatch.setattr(rm, "_git_has_changes", lambda w: True)
    monkeypatch.setattr(rm, "_download_gitcode_tarball", lambda *a, **k: None)
    monkeypatch.setattr(rm, "_download_and_extract_tarball", lambda *a, **k: None)
    tpl = dict(template)
    tpl.setdefault("source", "git")
    tpl.setdefault("source_repo", "o/src")
    tpl.setdefault("clone_url", "https://example.com/o/src.git")
    return rm.push_template_to_repo(tpl, "me", "tgt", "user_tok",
                                    bot_token="", provider=provider)


def test_s90_push_target_host_from_card_gitee(monkeypatch):
    calls = []
    assert _push({"id": "t"}, provider="gitee",
                 monkeypatch=monkeypatch, calls=calls).get("ok") is True
    remote = [c for c in calls if c[:2] == ["remote", "add"]]
    assert remote and "gitee.com/me/tgt.git" in remote[0][3]
    assert "gitcode.com" not in remote[0][3]


def test_s90_push_target_host_gitcode_parity(monkeypatch):
    calls = []
    assert _push({"id": "t"}, provider="gitcode",
                 monkeypatch=monkeypatch, calls=calls).get("ok") is True
    remote = [c for c in calls if c[:2] == ["remote", "add"]]
    assert remote and remote[0][3] == "https://oauth2:user_tok@gitcode.com/me/tgt.git"


def test_s90_push_target_github_legacy_branch(monkeypatch):
    calls = []
    assert _push({"id": "t"}, provider="github",
                 monkeypatch=monkeypatch, calls=calls).get("ok") is True
    remote = [c for c in calls if c[:2] == ["remote", "add"]]
    assert remote and "github.com/me/tgt.git" in remote[0][3]


def test_s90_tarball_dispatch_table():
    from src.domains.mgmt.user import repo_manager as rm
    assert "github" in rm._TEMPLATE_SOURCE_DOWNLOADERS
    assert "gitcode" in rm._TEMPLATE_SOURCE_DOWNLOADERS
    assert rm._TEMPLATE_SOURCE_DOWNLOADERS.get("nosuch") is None


def test_s90_tarball_dispatch_github_source(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    dl = []
    monkeypatch.setattr(rm, "_download_and_extract_tarball",
                        lambda url, w, t, headers=None: dl.append(url))
    monkeypatch.setattr(rm, "_run_git", lambda *a, **k: "")
    monkeypatch.setattr(rm, "_run_git_has_origin", lambda w: False)
    monkeypatch.setattr(rm, "_git_has_changes", lambda w: True)
    ok = rm.push_template_to_repo(
        {"id": "t", "source": "git", "source_platform": "github",
         "clone_url": "https://github.com/o/r.git", "source_repo": "o/r"},
        "me", "tgt", "user_tok", bot_token="", provider="gitcode")
    assert isinstance(ok, dict) and ok.get("ok") is True
    assert ok.get("pushed_to") == "main"
    assert dl and dl[0] == "https://api.github.com/repos/o/r/tarball"


def _push_with_git(monkeypatch, run_git, provider="gitlab"):
    from src.domains.mgmt.user import repo_manager as rm
    monkeypatch.setattr(rm, "_run_git", run_git)
    monkeypatch.setattr(rm, "_run_git_has_origin", lambda w: False)
    monkeypatch.setattr(rm, "_git_has_changes", lambda w: True)
    monkeypatch.setattr(rm, "_download_gitcode_tarball", lambda *a, **k: None)
    monkeypatch.setattr(rm, "_download_and_extract_tarball", lambda *a, **k: None)
    tpl = {"id": "t", "source": "git", "source_repo": "o/src",
           "clone_url": "https://example.com/o/src.git"}
    return rm.push_template_to_repo(tpl, "me", "tgt", "tok", provider=provider)


def test_empty_repo_uses_plain_push_to_main(monkeypatch):
    calls = []

    def _run_git(args, *a, **k):
        calls.append(list(args))
        return ""

    assert _push_with_git(monkeypatch, _run_git, provider="gitlab").get("ok") is True
    pushes = [c for c in calls if c and c[0] == "push"]
    assert len(pushes) == 1, f"普通 push 成功时不应再试其它路径: {pushes}"
    assert pushes[0][:3] == ["push", "-u", "origin"] and "HEAD:main" in pushes[0]
    assert "--force" not in pushes[0]


def test_existing_commit_escalates_to_force_then_protected_fallback(monkeypatch):
    calls = []

    def _run_git(args, *a, **k):
        calls.append(list(args))
        if args[:2] == ["push", "-u"] and "HEAD:main" in args:
            raise RuntimeError("! [rejected]        main -> main (non-fast-forward)")
        if args[:2] == ["push", "--force"]:
            raise RuntimeError(
                "remote: GitLab: You are not allowed to force push code to a protected branch on this project.\n"
                " ! [remote rejected] HEAD -> main (pre-receive hook declined)")
        return ""

    assert _push_with_git(monkeypatch, _run_git).get("ok") is True
    pushes = [c for c in calls if c and c[0] == "push"]
    assert [p[:2] for p in pushes] == [["push", "-u"], ["push", "--force"], ["push", "-u"]], pushes
    assert any(x.startswith("HEAD:feat/init-from-template-") for x in pushes[2]), pushes[2]


def test_other_push_errors_still_raise(monkeypatch):
    def _run_git(args, *a, **k):
        if args and args[0] == "push":
            raise RuntimeError("fatal: Authentication failed for 'https://gitlab.com/me/tgt.git/'")
        return ""

    with pytest.raises(RuntimeError) as ei:
        _push_with_git(monkeypatch, _run_git)
    assert "Authentication failed" in str(ei.value)
