from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
# 对比基线按顺序探测。原来只有 arch-weekly-11（weekly-11 的集成分支）三个写法，该分支早已
# 删除，`rev-parse --verify` 全部落空 → 门禁每次都是 1 skipped：看起来是绿的，其实从建成
# 起就没扫过任何文件。补上 CI 注入的目标分支环境变量与真实主分支。
_ENV_BASES = (
    "GITHUB_BASE_REF",                      # GitHub Actions pull_request
    "CI_MERGE_REQUEST_TARGET_BRANCH_NAME",  # GitLab / AtomGit MR
    "CHANGE_TARGET",                        # Jenkins
)
BASES = (
    "upstream/main",                        # 开发克隆里的主仓库 main（PR 的实际目标）
    "origin/main",
    "main",
    "grape-dev/arch-weekly-11",
    "arch-weekly-11",
    "origin/arch-weekly-11",
)

SELF = "tests/arch/test_public_docs_redaction.py"

FORBIDDEN = {
    "个人账号名": "yang-aiwu-new",
    "个人署名": "liufei_cloud",
    "平台账号": "gcw_3FZApeLT",
    "真实库名(mgmt)": "grape_dev_mgmt",
    "真实库名(insight)": "grape_dev_insight",
    "个人目录": "/home/liufei",
    "备份实路径": "/root/backup-rc",
}
SCOPES = ("docs/", "scripts/", "tests/", "src/")


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, timeout=60)


def _candidates() -> list[str]:
    out: list[str] = []
    for env in _ENV_BASES:
        val = (os.environ.get(env) or "").strip()
        if val:
            out.extend((val, f"origin/{val}"))
    out.extend(BASES)
    return out


def _changed_files() -> list[str]:
    if _git("rev-parse", "--is-inside-work-tree").returncode != 0:
        pytest.skip("not a git work tree")
    tried = _candidates()
    base = ""
    for cand in tried:
        if _git("rev-parse", "--verify", "--quiet", cand).returncode == 0:
            base = cand
            break
    if not base:
        pytest.skip(
            "找不到可用对比基线（试过 %s）。浅克隆请先 fetch 目标分支，"
            "或设 GITHUB_BASE_REF / CI_MERGE_REQUEST_TARGET_BRANCH_NAME" % ", ".join(tried)
        )
    mb = _git("merge-base", base, "HEAD")
    if mb.returncode != 0:
        pytest.skip(f"基线 {base} 与 HEAD 无 merge-base（浅克隆历史不全）")
    out = _git("diff", "--name-only", f"{mb.stdout.strip()}...HEAD")
    if out.returncode != 0:
        pytest.skip(f"diff 取不到（基线 {base}）：{out.stderr.strip()}")
    return [l for l in out.stdout.splitlines() if l.strip()]


def test_s17_changed_files_carry_no_real_identifiers():
    files = _changed_files()
    if not files:
        # 基线对 HEAD 没有额外提交（直接在 main 上跑、或分支已合并）时无内容可扫。
        # 这里 skip 而不是 assert：原来那句 `assert files, "diff 为空——扫描口径坏了"`
        # 在 main 上必然误报。
        pytest.skip("相对基线无变更文件（在 main 上跑或分支已合并），无内容可扫")
    hits = []
    for rel in files:
        if rel == SELF or not rel.startswith(SCOPES):
            continue
        f = ROOT / rel
        if not f.exists() or f.suffix in {".pyc"}:
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for label, needle in FORBIDDEN.items():
            if needle in text:
                hits.append(f"{rel}: {label} ({needle})")
    tail = f"\n…… 共 {len(hits)} 处，仅显示前 20 处；被截断的同样要清掉。" if len(hits) > 20 else ""
    assert not hits, "本分支变更文件仍含真实标识：\n" + "\n".join(hits[:20]) + tail
