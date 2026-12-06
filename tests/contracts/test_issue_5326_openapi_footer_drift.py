"""Issue #5326：契约副本 x-source-commit 悬空 sha 守护（drift lint）。

漂移形态（本 PR round-12 实锤）：f294e76e15 提交的
src/api/frontend/shell/openapi.json footer 写着 2ae0e33b6a——生成发生在
rebase 中途，src/api/openapi.py::_source_commit() 的 `git rev-parse --short
HEAD` 兜底捕获了随即被改写的中间 commit，事后任何可达历史查无此 sha
（git cat-file 报 Not a valid object name），来源声明不可验证。

本 PR 自身 round-10（4cdc555cdb）/round-11（4e89924f23）两次把
「footer 指向被审链上的 commit」确立为验收口径，本测试把该口径固化成
可执行断言，防再次回退：

1. 已提交副本的 x-source-commit 必须解析为真 commit 且在 HEAD 祖先链上
   （'unknown' 哨兵值豁免——无 git 环境的生成场景）；
2. _source_commit() 在 HEAD detached（rebase 中途形态）时不得采信
   git 兜底，宁可 'unknown' 也不发注定悬空的 sha（`git commit --amend`
   保持 HEAD attached，不在该守卫范围内——见 openapi.py docstring）。
"""
import json
import subprocess
from pathlib import Path

from src.api import openapi as openapi_mod

_REPO = Path(__file__).resolve().parents[2]
# round-16 F-3：同批 rebaseline 共写出三份契约工件，悬空 sha 三处同构（不得只看单份）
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
    """口径（round-10/11/16 一致）：footer 必须是 HEAD 祖先链上的真 commit。

    逐份断言三份契约工件（shell 副本 / 契约基线 / 发布对账基线）——round-16
    F-1/F-2 实锤：rebase 中途 rebaseline 一次写三份，只看单份漏掉另两份。
    """
    for rel, key in _ARTIFACTS:
        path = _REPO / rel
        assert path.is_file(), f"契约工件缺失: {rel}"
        footer = json.loads(path.read_text(encoding="utf-8")).get(key, "")
        assert footer, f"{rel} 缺少 {key}"
        if footer == "unknown":  # 无 git 环境生成的哨兵值，来源声明未造假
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
    """rebase 中途（HEAD detached）不得采信 git 兜底 → 'unknown'。"""
    monkeypatch.delenv("GRAPE_SOURCE_COMMIT", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.setattr(openapi_mod, "_source_commit_cache", None)

    def fake_run(cmd, **kw):
        # symbolic-ref -q HEAD 失败（detached）= 未完成 rebase 形态
        return _Proc(1) if "symbolic-ref" in cmd else _Proc(0, "deadbee123")

    monkeypatch.setattr(openapi_mod.subprocess, "run", fake_run)
    assert openapi_mod._source_commit() == "unknown"


def test_source_commit_trusts_git_fallback_on_branch_head(monkeypatch):
    """正常形态（HEAD 在分支上）兜底行为不变。"""
    monkeypatch.delenv("GRAPE_SOURCE_COMMIT", raising=False)
    monkeypatch.delenv("GIT_COMMIT", raising=False)
    monkeypatch.setattr(openapi_mod, "_source_commit_cache", None)

    def fake_run(cmd, **kw):
        if "symbolic-ref" in cmd:
            return _Proc(0, "refs/heads/main")
        return _Proc(0, "f294e76e15")

    monkeypatch.setattr(openapi_mod.subprocess, "run", fake_run)
    assert openapi_mod._source_commit() == "f294e76e15"


#: 制品 → (footer 键, 制品内版本取值) —— 三份工件同构（round-4 架构守护 Informational-1）
_ARTIFACT_VERSIONS = (
    ("src/api/frontend/shell/openapi.json", "x-source-commit", lambda d: (d.get("info") or {}).get("version", "")),
    ("help/api/openapi-baseline.json", "x-source-commit", lambda d: (d.get("info") or {}).get("version", "")),
    ("contracts/openapi_baseline.json", "source_commit", lambda d: d.get("contract_version", "")),
)


def test_footer_commit_tree_version_matches_artifact():
    """footer 指向的提交，其树内的 CONTRACT_VERSION 必须等于制品声明版本。

    第 3 轮实锤过的缺口：制品 version 已递进到 2.3.1b1，footer 却盖在 `78c9fd87` 上，
    而该提交树里还是 2.3.1a1 —— 「可解析 + 是祖先」全部成立，导出语义却是假的。
    本断言把「出处声明」收紧到「出处提交确实产出了这份版本」。
    """
    for rel, footer_key, version_of in _ARTIFACT_VERSIONS:
        data = json.loads((_REPO / rel).read_text(encoding="utf-8"))
        footer = str(data.get(footer_key) or "").strip()
        version = str(version_of(data) or "").strip()
        assert footer and version, f"{rel} 缺 {footer_key} 或版本字段"
        if footer == "unknown":      # 无 git 环境生成：来源声明不造假，跳过版本对照
            continue
        shown = _git("show", f"{footer}:src/api/contract_versioning.py")
        assert shown.returncode == 0, f"{rel} footer={footer} 取不到该提交的版本常量"
        assert f'CONTRACT_VERSION = "{version}"' in shown.stdout, (
            f"{rel} 声明版本 {version}，但 footer {footer} 的树内版本不是它"
            f"（制品与出处提交不同代）")


def test_all_artifact_footers_agree():
    """三份契约制品必须同批生成 —— footer 代际不一致说明只重盖了其中一份。

    第 5 轮实锤：`91bb90c1` 的 shell 副本 footer 仍指 `18a9da5619`，两份 baseline 换成
    `b8eef628cd`；版本号相同，所以「版本常量一致」断言照样绿，发布对账却看到两次生成。
    """
    seen = {}
    for rel, footer_key, _ in _ARTIFACT_VERSIONS:
        footer = str(json.loads((_REPO / rel).read_text(encoding="utf-8")).get(footer_key) or "").strip()
        assert footer, f"{rel} 缺 {footer_key}"
        if footer == "unknown":      # 无 git 环境生成：不参与一致性比对
            continue
        seen[rel] = footer
    assert len(set(seen.values())) <= 1, f"三份制品 footer 代际不一致：{seen}"
