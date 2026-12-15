"""[install-pull layout 12-07] 程序目录 /opt/grape-pw + 老目录迁移必须留在脚本里。

裁定（2026-12-07）：程序目录对齐 /opt 层的缩写风格（/opt/grape-cw、/opt/grape-pw）；
state 目录保持角色全称并加 workers/ 键层；unit 名不变；cloud worker 全不动。

红证：删掉 0.5 迁移段（或去掉迁移里的 `rm -rf "$VENV"`），
test_legacy_program_dir_is_migrated / test_venv_is_dropped_after_move 即红。
"""
import os
import re

import pytest

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_ROOT, "scripts", "install-pull.sh")


def _src() -> str:
    with open(_SCRIPT, encoding="utf-8") as f:
        return f.read()


def test_program_dir_uses_grape_pw():
    src = _src()
    m = re.search(r'^INSTALL_DIR="([^"]+)"', src, re.M)
    assert m, "INSTALL_DIR not found"
    assert m.group(1) == "/opt/grape-pw/$CRED_KEY", (
        f"program dir must be /opt/grape-pw/<key> (matches /opt/grape-cw style), got {m.group(1)}")


def test_state_dir_keeps_full_name_with_workers_level():
    src = _src()
    m = re.search(r'^STATE_DIR="([^"]+)"', src, re.M)
    assert m, "STATE_DIR not found"
    assert m.group(1) == "/var/lib/grape/pull-worker/workers/$CRED_KEY", (
        "state dir must keep the full role name (pull-worker, like cloud-worker) and put "
        f"per-credential dirs under workers/, got {m.group(1)}")


def test_unit_name_unchanged():
    src = _src()
    m = re.search(r'^SERVICE_NAME="([^"]+)"', src, re.M)
    assert m, "SERVICE_NAME not found"
    assert m.group(1) == "grape-pull-worker-$CRED_KEY", (
        "unit name is intentionally NOT renamed (2026-12-07 ruling): it already matches "
        f"the pull-worker state name, got {m.group(1)}")


def test_legacy_program_dir_is_migrated():
    src = _src()
    assert "/opt/grape-pull/$CRED_KEY" in src, "legacy program dir path not referenced"
    assert re.search(r'mv "\$LEGACY_INSTALL_DIR" "\$INSTALL_DIR"', src), (
        "installs that already have /opt/grape-pull/<key> must be moved, not left behind "
        "(a leftover dir means the unit keeps running the old path, or a duplicate worker)")


def test_venv_is_dropped_after_move():
    """venv 里是绝对路径（pyvenv.cfg home= 与每个 bin/* shebang），搬完必须重建。"""
    src = _src()
    i = src.index('LEGACY_INSTALL_DIR="/opt/grape-pull/$CRED_KEY"')
    j = src.index("# ===== 1. download", i)
    block = src[i:j]
    assert 'rm -rf "$VENV"' in block, (
        "after moving the program dir the venv must be dropped -- its pyvenv.cfg home= and "
        "bin/* shebangs still point at the old path")


def test_legacy_state_dir_is_migrated():
    src = _src()
    i = src.index('LEGACY_STATE_DIR="/var/lib/grape/pull-worker/$CRED_KEY"')
    assert 'mv "$LEGACY_STATE_DIR" "$STATE_DIR"' in src[i:i + 400], (
        "state moved from pull-worker/<key> to pull-worker/workers/<key> must be carried over")


@pytest.mark.parametrize("path", ["/opt/grape-pull/$CRED_KEY",
                                  "/var/lib/grape/pull-worker/$CRED_KEY"])
def test_stale_unkeyed_roots_are_cleaned(path):
    """根层残留（老 whoami.json / 空的老目录）不留在地上。"""
    src = _src()
    if path.startswith("/var/lib"):
        assert "rm -f /var/lib/grape/pull-worker/whoami.json" in src, (
            "pre-12-07 workers wrote an un-keyed whoami.json at the state root (two "
            "credentials overwrote each other); the migration drops it")
    else:
        assert "rmdir /opt/grape-pull" in src, (
            "the old /opt/grape-pull parent should be removed when it becomes empty")