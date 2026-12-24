import importlib.util
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents.hermes_acp import _build_overlay_home

GW_ENTRIES = ("gateway.sock", "gateway.sock.path", "gateway.lock",
              "gateway.pid", "gateway_state.json", "gateway-starts.log")


def _mk_shared_home(root):
    src = os.path.join(root, "shared_home")
    os.makedirs(os.path.join(src, "skills"), exist_ok=True)
    with open(os.path.join(src, "gateway.lock"), "w", encoding="utf-8") as f:
        f.write("lock")
    os.symlink(os.path.join(src, "gateway.lock"), os.path.join(src, "gateway.sock"))
    for name in ("gateway.pid", "gateway_state.json", "gateway-starts.log"):
        with open(os.path.join(src, name), "w", encoding="utf-8") as f:
            f.write("x")
    with open(os.path.join(src, "skills", "a.md"), "w", encoding="utf-8") as f:
        f.write("skill")
    return src


def test_gateway_control_files_not_mirrored(tmp_path):
    src = _mk_shared_home(str(tmp_path))
    iso = os.path.join(str(tmp_path), "iso_home")
    os.makedirs(iso, exist_ok=True)

    _build_overlay_home(iso, src)

    for name in GW_ENTRIES:
        assert not os.path.lexists(os.path.join(iso, name)), (
            f"{name} 不应被镜像进任务隔离 home（会导致 hermes ACP session/new 被拒 -32603）")


def test_legacy_gateway_links_cleaned(tmp_path):
    import shutil

    src = _mk_shared_home(str(tmp_path))
    iso = os.path.join(str(tmp_path), "iso_home")
    os.makedirs(iso, exist_ok=True)
    for name in ("gateway.lock", "gateway.pid", "gateway_state.json"):
        os.symlink(os.path.join(src, name), os.path.join(iso, name))

    _build_overlay_home(iso, src)

    for name in ("gateway.lock", "gateway.pid", "gateway_state.json"):
        assert not os.path.islink(os.path.join(iso, name)), f"{name} 遗留符号链接未被清理"
        assert not os.path.lexists(os.path.join(iso, name)), f"{name} 仍存在于隔离 home"
    assert os.path.lexists(os.path.join(iso, "skills"))
