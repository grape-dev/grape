import subprocess

from src.domains.runtime.engine.delivery_verify import (
    _delivery_platform_dirt,
    _filter_platform_artifacts,
    _porcelain_paths,
    workdir_has_delivery_evidence,
)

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
    _git(["init", "-q", "."], tmp_path)
    _git(["config", "user.email", "t@example.com"], tmp_path)
    _git(["config", "user.name", "t"], tmp_path)
    for name in PLATFORM_NAMES:
        (tmp_path / name).write_text("{}")
    (tmp_path / ".skills").mkdir(exist_ok=True)
    (tmp_path / ".skills" / "x.md").write_text("x")

    has, why = workdir_has_delivery_evidence(str(tmp_path), "")
    assert has is False
    assert "平台物化产物" not in why
    assert "干净" in why


def test_real_change_still_counts_as_evidence(tmp_path):
    _git(["init", "-q", "."], tmp_path)
    _git(["config", "user.email", "t@example.com"], tmp_path)
    _git(["config", "user.name", "t"], tmp_path)
    (tmp_path / ".grape-workspace-lease.json").write_text("{}")
    (tmp_path / "README.md").write_text("real")

    has, why = workdir_has_delivery_evidence(str(tmp_path), "")
    assert has is True
    assert "过滤平台物化产物后" in why


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_platform_artifact_is_single_source_aligned():
    from src.domains.runtime.engine import repogit as _rg
    names, prefixes = _delivery_platform_dirt()
    assert set(names) == set(_rg._DIRT_IGNORE_NAMES)
    assert set(prefixes) == set(_rg._DIRT_IGNORE_PREFIXES)
