from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def load_migration_module(name: str):
    path = _REPO_ROOT / "scripts" / "migrations" / f"{name}.py"
    if not path.exists():
        raise FileNotFoundError(f"migration module missing: {path}")
    module = sys.modules.get(name)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"migration module not loadable: {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    sys.modules[name] = module
    return module
