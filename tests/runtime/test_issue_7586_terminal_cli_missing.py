"""Issue #7586：引擎 CLI 缺失终态识别与注册/调度状态收敛。

切片覆盖（与 docs/issue-7586/task.md 对应）：
- 解析器收敛：探针默认走 os_adapter.find_cli，systemd 窄 PATH 下 fallback 目录可命中；
- 终态分类：cli_missing 归因、终态窗口不按 300s 续期、终态审计幂等、恢复通知；
- 脱敏：credential 只出前缀+hash，任何分支无令牌明文；
- installed 收敛：engine_health_ok 远端分支增 installed，写入侧派生 offline；
- 软归档：僵尸 runtime 幂等 soft_archive，不 DELETE。
"""
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.engine import backend_capability as bc
from src.domains.runtime.engine import os_adapter as oa


# ── 切片 1：解析器收敛 ────────────────────────────────────────────────

class TestEngineSearchPaths:
    @pytest.mark.parametrize("tail", [
        os.path.join(".local", "bin"),
        os.path.join(".npm-global", "bin"),
        os.path.join(".bun", "bin"),
    ])
    def test_home_fallback_dirs_present(self, tail):
        home = oa.home_dir()
        paths = oa.engine_search_paths("codex")
        assert os.path.join(home, tail, "codex") in paths

    def test_usr_local_bin_present(self):
        assert os.path.join("/usr/local/bin", "codex") in oa.engine_search_paths("codex")

    def test_root_bun_bin_present(self):
        assert "/root/.bun/bin/codex" in oa.engine_search_paths("codex")

    def test_dedup(self):
        paths = oa.engine_search_paths("codex")
        assert len(paths) == len(set(paths))


class TestProbeResolver:
    def test_default_resolver_is_find_cli(self, monkeypatch):
        monkeypatch.setattr(oa, "find_cli", lambda cli: f"/fallback/{cli}")
        out = bc.probe_engine_capability("codex", force=True)
        assert out["status"] == bc.STATUS_AVAILABLE
        assert out["executable"] == "/fallback/codex"

    def test_find_cli_hits_usr_local_bin_on_narrow_path(self, monkeypatch):
        # systemd 窄 PATH：shutil.which 解析不到，CLI 实际位于 /usr/local/bin
        monkeypatch.setattr(os, "environ", {**os.environ, "PATH": "/usr/bin:/bin"})
        monkeypatch.setattr(oa.shutil, "which", lambda cli: None)
        real_isfile = os.path.isfile

        def fake_isfile(path):
            return path == "/usr/local/bin/codex" or real_isfile(path)

        monkeypatch.setattr(oa.os.path, "isfile", fake_isfile)
        monkeypatch.setattr(oa.os, "access", lambda p, m: True)
        assert oa.find_cli("codex") == "/usr/local/bin/codex"
        out = bc.probe_engine_capability("codex", force=True)
        assert out["status"] == bc.STATUS_AVAILABLE
        assert out["executable"] == "/usr/local/bin/codex"

    def test_gui_desktop_host_excluded(self, monkeypatch):
        # 桌面 GUI 宿主（codearts.exe 落桌面安装根）不得被 fallback 目录扫描放行
        monkeypatch.setattr(oa, "is_gui_desktop_host",
                            lambda cli, path: path == "/usr/local/bin/codearts")
        monkeypatch.setattr(oa.shutil, "which", lambda cli: None)
        real_isfile = os.path.isfile

        def fake_isfile(path):
            return path == "/usr/local/bin/codearts" or real_isfile(path)

        monkeypatch.setattr(oa.os.path, "isfile", fake_isfile)
        assert oa.find_cli("codearts") == ""
