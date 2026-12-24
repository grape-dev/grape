import inspect
from pathlib import Path

import pytest

from src.api import merge_gate
from src.domains.runtime.vcs.git_repo_support import _pull_files_fetch_all
from src.domains.runtime.vcs import files_enrich


def _files(prefix, count):
    return [{"filename": f"{prefix}{i}.py", "status": "modified"} for i in range(count)]


def _page_of(url):
    if "page=" not in url:
        return 1
    return int(url.split("page=")[1].split("&")[0])


def _install_upstream(monkeypatch, pages, *, provider="gitcode"):
    calls = {"pages": []}

    def _req(p, method, url, token="", body=None):
        page = _page_of(url)
        calls["pages"].append(page)
        assert 1 <= page <= len(pages), f"请求了未准备的 page={page}"
        return pages[page - 1]

    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", _req)
    return calls


def _github_pages():
    return [_files("gh-a-", 100), _files("gh-b-", 20)]


def _gitcode_pages():
    return [
        {"files": _files("gc-a-", 100), "_pagination": {"changed_files": 120}},
        {"files": _files("gc-b-", 20), "_pagination": {"changed_files": 120}},
    ]


def _gitlab_pages():
    changes = [{"new_path": f"gl{i}.py", "old_path": f"gl{i}.py"} for i in range(120)]
    return [{"changes": changes}]


@pytest.mark.parametrize("provider,pages", [
    ("github", _github_pages()),
    ("gitcode", _gitcode_pages()),
    ("gitlab", _gitlab_pages()),
])
def test_merge_gate_pull_files_all_pages_three_shapes(monkeypatch, provider, pages):
    _install_upstream(monkeypatch, pages, provider=provider)
    files = merge_gate._pull_files_all_pages("o", "r", 7, provider, "tok")
    assert len(files) == 120
    assert len({f.get("filename") for f in files}) == 120


@pytest.mark.parametrize("provider,pages", [
    ("github", _github_pages()),
    ("gitcode", _gitcode_pages()),
    ("gitlab", _gitlab_pages()),
])
def test_files_enrich_fetch_files_via_api_three_shapes(monkeypatch, provider, pages):
    _install_upstream(monkeypatch, pages, provider=provider)
    monkeypatch.setattr(files_enrich, "get_platform_card", lambda _p: object())
    files = files_enrich.fetch_files_via_api(
        provider, {"pull_request": {"number": 7}}, "gitcode:o/r", "tok",
        provider=provider)
    assert len(files) == 120
    assert len({f.get("filename") for f in files}) == 120


def test_no_upstream_total_does_not_use_page_count_as_total(monkeypatch):
    _install_upstream(monkeypatch, [_files("gh", 100), []], provider="github")
    files, hint, complete = _pull_files_fetch_all("o", "r", 7, "github", "tok")
    assert len(files) == 100
    assert hint is None
    assert complete is True


def test_unknown_shape_is_empty_and_not_a_zero_changed_list(monkeypatch):
    _install_upstream(monkeypatch, [{"ok": True}], provider="gitcode")
    files, hint, complete = _pull_files_fetch_all("o", "r", 7, "gitcode", "tok")
    assert files == []
    assert hint is None
    assert complete is False


def test_both_consumers_delegate_to_single_impl():
    mg_src = inspect.getsource(merge_gate._pull_files_all_pages)
    fe_src = inspect.getsource(files_enrich.fetch_files_via_api)
    assert "_pull_files_fetch_all" in mg_src
    assert "for page in range" not in mg_src
    assert "_pull_files_fetch_all" in fe_src
    assert "for page in range" not in fe_src


def test_repo_has_single_pull_files_pagination_loop():
    root = Path(__file__).resolve().parents[2] / "src"
    hits = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "for page in range(1, _PULL_FILES_MAX_PAGES" in text:
            hits.append(str(path.relative_to(root)))
    assert hits == ["domains/runtime/vcs/git_repo_support.py"], hits

def test_gitlab_top_level_diff_normalized_for_conflict_scan(monkeypatch):
    conflict = "@@ -1 +1 @@\n+<<<<<<< HEAD\n+x\n+=======\n+y\n+>>>>>>> b\n"
    changes = [{"old_path": "a.py", "new_path": "a.py", "diff": conflict}]
    _install_upstream(monkeypatch, [{"changes": changes}], provider="gitlab")
    files, _hint, _complete = _pull_files_fetch_all("o", "r", 7, "gitlab", "tok")
    assert files[0]["patch"]["diff"] == conflict
    assert "diff" not in files[0], "顶层 diff 应被收敛进 .patch.diff"
    hits = merge_gate.scan_pull_files(files)
    assert hits["hard_hits"] == {"a.py": 2}
    assert hits["soft_hits"] == {"a.py": 1}


def test_incomplete_scan_leaves_a_warning_signal(monkeypatch, caplog):
    pages = [{"files": [{"filename": f"cap-{p}-{i}.py"} for i in range(100)]}
             for p in range(1, 21)]
    _install_upstream(monkeypatch, pages)
    with caplog.at_level("WARNING"):
        files = merge_gate._pull_files_all_pages("o", "r", 7, "gitcode", "tok")
    assert len(files) == 2000
    assert any("pull files incomplete" in rec.message for rec in caplog.records)


def test_files_enrich_warns_on_incomplete_scan(monkeypatch, caplog):
    pages = [{"files": [{"filename": f"cap-{p}-{i}.py"} for i in range(100)]}
             for p in range(1, 21)]
    _install_upstream(monkeypatch, pages)
    with caplog.at_level("WARNING"):
        files = files_enrich.fetch_files_via_api(
            "pr", {}, "gitcode:o/r", "tok", provider="gitcode", pr_number="7")
    assert len(files) == 2000
    assert any("pull files incomplete" in rec.message for rec in caplog.records)
