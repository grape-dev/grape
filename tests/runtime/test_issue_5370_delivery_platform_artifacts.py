"""Issue #5370（PR #2879 第 4 轮复审 F2）：零产出门禁不得把平台物化文件当交付证据。

平台在任务执行期间往工作区写自有辅助文件（租约标记、.skills/ 等物化目录、askpass 脚本），
它们以未跟踪条目出现在 ``git status --porcelain``。原实现「porcelain 非空即判有交付」会把
这些平台自产物当成交付证据，零产出门禁因此漏判（本应 demote 的「拒绝写∧零产出」任务被
放行）。整改：``workdir_has_delivery_evidence`` 在「有改动」判据前先过滤平台物化产物。
"""
import subprocess

from src.domains.runtime.engine.delivery_verify import (
    _delivery_platform_dirt,
    _filter_platform_artifacts,
    _porcelain_paths,
    workdir_has_delivery_evidence,
)

# 平台物化产物（真源 = repogit._DIRT_IGNORE_NAMES / _DIRT_IGNORE_PREFIXES）
PLATFORM_NAMES = (".grape-workspace.json", ".grape-workspace-lease.json",
                  ".git-askpass.sh", ".git-askpass-wrapper.sh")
PLATFORM_PREFIXES = (".skills/", ".project-info/", ".knowledge/", ".org-context/")


def test_porcelain_path_parsing():
    assert _porcelain_paths(" M real.py") == ["real.py"]
    assert _porcelain_paths("?? .skills/") == [".skills/"]
    assert _porcelain_paths("R  old.py -> .knowledge/x") == ["old.py", ".knowledge/x"]
    assert _porcelain_paths('?? ".project-info/a b"') == [".project-info/a b"]


def test_filter_drops_platform_artifacts_keeps_real():
    lines = [
        "?? .skills/",
        "?? .grape-workspace-lease.json",
        "?? .grape-workspace.json",
        "?? .git-askpass.sh",
        "?? .org-context/x",
        "R  old.py -> .knowledge/y",
        " M real.py",
        "?? src/new.py",
    ]
    kept = _filter_platform_artifacts(lines)
    assert kept == [" M real.py", "?? src/new.py"]


def test_filter_platform_only_gives_no_evidence(tmp_path):
    """工作区只有平台物化产物 → 判「无交付证据」（不再误判有改动）。"""
    _git(["init", "-q", "."], tmp_path)
    _git(["config", "user.email", "t@example.com"], tmp_path)
    _git(["config", "user.name", "t"], tmp_path)
    # 造平台物化条目（未跟踪，无 .gitignore）
    for name in PLATFORM_NAMES:
        (tmp_path / name).write_text("{}")
    (tmp_path / ".skills").mkdir(exist_ok=True)
    (tmp_path / ".skills" / "x.md").write_text("x")

    has, why = workdir_has_delivery_evidence(str(tmp_path), "")
    assert has is False
    assert "平台物化产物" not in why  # 过滤后无真实改动，走「工作区干净」分支
    assert "干净" in why


def test_real_change_still_counts_as_evidence(tmp_path):
    """真实改动仍判有交付（过滤不误伤正常产物）。"""
    _git(["init", "-q", "."], tmp_path)
    _git(["config", "user.email", "t@example.com"], tmp_path)
    _git(["config", "user.name", "t"], tmp_path)
    (tmp_path / ".grape-workspace-lease.json").write_text("{}")  # 平台产物，应被忽略
    (tmp_path / "README.md").write_text("real")                  # 真实交付

    has, why = workdir_has_delivery_evidence(str(tmp_path), "")
    assert has is True
    assert "过滤平台物化产物后" in why


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_platform_artifact_is_single_source_aligned():
    """filter 的名字/前缀必须与 repogit 脏检测白名单同源（防两处口径漂移）。"""
    from src.domains.runtime.engine import repogit as _rg
    names, prefixes = _delivery_platform_dirt()
    assert set(names) == set(_rg._DIRT_IGNORE_NAMES)
    assert set(prefixes) == set(_rg._DIRT_IGNORE_PREFIXES)
