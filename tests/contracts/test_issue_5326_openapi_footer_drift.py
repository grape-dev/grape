import json
import subprocess
from pathlib import Path

from src.api import openapi as openapi_mod

_REPO = Path(__file__).resolve().parents[2]
_ARTIFACTS = (
    ("src/api/frontend/shell/openapi.json", "x-source-commit"),
    ("contracts/openapi_baseline.json", "source_commit"),
    ("help/api/openapi-baseline.json", "x-source-commit"),
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(_REPO), *args],
        capture_output=True, text=True, timeout=10,
    )


def test_committed_copy_footer_resolves_to_ancestor_commit():
    for rel, key in _ARTIFACTS:
        path = _REPO / rel
        assert path.is_file(), f"契约工件缺失: {rel}"
        footer = json.loads(path.read_text(encoding="utf-8")).get(key, "")
        assert footer, f"{rel} 缺少 {key}"
        if footer == "unknown":
            continue
        assert _git("cat-file", "-t", footer).returncode == 0, (
            f"{rel} {key}={footer} 不可解析（悬空 sha，rebase 改写后未 rebaseline）"
        )
        anc = _git("merge-base", "--is-ancestor", footer, "HEAD")
        assert anc.returncode == 0, (
            f"{rel} {key}={footer} 不在 HEAD 祖先链上（过期指针）"
        )


class _Proc:
    def __init__(self, rc: int, out: str = ""):
        self.returncode = rc
        self.stdout = out


def test_source_commit_refuses_git_fallback_on_detached_head(monkeypatch):
    monkeypatch.delenv("GRAPE_SOURCE_COMMIT", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.setattr(openapi_mod, "_source_commit_cache", None)

    def fake_run(cmd, **kw):
        return _Proc(1) if "symbolic-ref" in cmd else _Proc(0, "deadbee123")

    monkeypatch.setattr(openapi_mod.subprocess, "run", fake_run)
    assert openapi_mod._source_commit() == "unknown"


def test_source_commit_trusts_git_fallback_on_branch_head(monkeypatch):
    monkeypatch.delenv("GRAPE_SOURCE_COMMIT", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.setattr(openapi_mod, "_source_commit_cache", None)

    def fake_run(cmd, **kw):
        if "symbolic-ref" in cmd:
            return _Proc(0, "refs/heads/main")
        return _Proc(0, "f294e76e15")

    monkeypatch.setattr(openapi_mod.subprocess, "run", fake_run)
    assert openapi_mod._source_commit() == "f294e76e15"


_ARTIFACT_VERSIONS = (
    ("src/api/frontend/shell/openapi.json", "x-source-commit", lambda d: (d.get("info") or {}).get("version", "")),
    ("help/api/openapi-baseline.json", "x-source-commit", lambda d: (d.get("info") or {}).get("version", "")),
    ("contracts/openapi_baseline.json", "source_commit", lambda d: d.get("contract_version", "")),
)


def test_footer_commit_tree_version_matches_artifact():
    for rel, footer_key, version_of in _ARTIFACT_VERSIONS:
        data = json.loads((_REPO / rel).read_text(encoding="utf-8"))
        footer = str(data.get(footer_key) or "").strip()
        version = str(version_of(data) or "").strip()
        assert footer and version, f"{rel} 缺 {footer_key} 或版本字段"
        if footer == "unknown":
            continue
        shown = _git("show", f"{footer}:src/api/contract_versioning.py")
        assert shown.returncode == 0, f"{rel} footer={footer} 取不到该提交的版本常量"
        assert f'CONTRACT_VERSION = "{version}"' in shown.stdout, (
            f"{rel} 声明版本 {version}，但 footer {footer} 的树内版本不是它"
            f"（制品与出处提交不同代）")


def test_all_artifact_footers_agree():
    seen = {}
    for rel, footer_key, _ in _ARTIFACT_VERSIONS:
        footer = str(json.loads((_REPO / rel).read_text(encoding="utf-8")).get(footer_key) or "").strip()
        assert footer, f"{rel} 缺 {footer_key}"
        if footer == "unknown":
            continue
        seen[rel] = footer
    assert len(set(seen.values())) <= 1, f"三份制品 footer 代际不一致：{seen}"
