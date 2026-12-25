import inspect


def _src() -> str:
    from src.domains.runtime import issues_center as ic

    return inspect.getsource(ic.create_task_via_issue)


def test_dedup_lookup_is_offloaded():
    src = _src()
    lines = [ln.strip() for ln in src.splitlines()]
    direct = [ln for ln in lines
              if ln.startswith("issue_num = _find_open_issue_by_title(")]
    assert not direct, f"查重调用仍是同步直调: {direct}"
    assert "asyncio.to_thread(" in src
    assert "_find_open_issue_by_title" in src


def test_create_issue_is_offloaded():
    src = _src()
    lines = [ln.strip() for ln in src.splitlines()]
    direct = [ln for ln in lines if ln.startswith("resp = _create_issue_unified(")]
    assert not direct, f"建单调用仍是同步直调: {direct}"
    assert "_create_issue_unified" in src


def test_no_bare_urlopen_in_async_issue_path():
    from src.domains.runtime import issues_center as ic

    src = inspect.getsource(ic)
    assert "urllib.request.urlopen(" not in src, (
        "issues_center 内不应再有同步 urlopen（出站应经 VcsApiClient 且在线程池执行）")


def test_clarify_issue_offloads_outbound():
    import inspect

    from src.domains.runtime.routes import issues as rt

    src = inspect.getsource(rt.clarify_issue)
    direct_gh = [ln.strip() for ln in src.splitlines()
                 if ln.strip().startswith("_gh_resp = _github_req(")]
    assert not direct_gh, f"GitHub 出站仍直调: {direct_gh}"
    direct_gc = [ln.strip() for ln in src.splitlines()
                 if ln.strip().startswith("_resp = _client.post_issue_comment(")]
    assert not direct_gc, f"GitCode 出站仍直调: {direct_gc}"
    assert src.count("asyncio.to_thread(") >= 2
