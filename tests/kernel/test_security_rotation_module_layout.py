"""CS1-01：security_rotation 模块拆分布局守卫（防回退为大单文件）。"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "src" / "kernel" / "security_rotation"
MAX_MODULE_LINES = 700


def test_security_rotation_is_package_with_thin_facade():
    assert PKG.is_dir()
    assert not (ROOT / "src" / "kernel" / "security_rotation.py").exists()
    facade = (PKG / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(facade)
    defs = [n.name for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.ClassDef))]
    assert defs == ["__getattr__"]
    assert "from .engine import run_due_rotations" in facade


def test_security_rotation_submodules_are_bounded_and_kernel_only():
    files = sorted(PKG.glob("*.py"))
    assert len(files) >= 10
    for f in files:
        lines = f.read_text(encoding="utf-8").splitlines()
        assert len(lines) <= MAX_MODULE_LINES, f"{f.name} lines={len(lines)}"
        text = "\n".join(lines)
        assert "src.domains" not in text and "from src.domains" not in text


def test_facade_public_contract_excludes_stdlib_and_private_helpers():
    from src.kernel import security_rotation as rot
    assert set(rot.__all__) == {
        "DOMAINS", "ENV_SECRET_NAMES", "KID_PREFIXES", "RotationError",
        "acquire_lock", "prune_domain", "release_lock", "rotate_domain",
        "rotation_status", "run_due_rotations",
        "start_rotation_scheduler", "stop_rotation_scheduler",
    }
    for leaked in ("os", "secrets", "log", "annotations", "_hooks"):
        assert leaked not in rot.__all__
    assert rot.os is not None and rot.secrets is not None


def test_scheduler_state_is_forwarded_live_from_scheduler_module(monkeypatch):
    from src.kernel import security_rotation as rot
    from src.kernel.security_rotation import scheduler
    sentinel = object()
    monkeypatch.setattr(scheduler, "_scheduler_thread", sentinel)
    assert rot._scheduler_thread is sentinel
