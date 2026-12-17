"""migrations 模块共享加载器（90 轮 CS1-14：消除三份重复实现）。

`spec`/`spec.loader` 缺失（打包/镜像未带 scripts/）时抛带文件路径的具体
异常——调用方按失败上报，不再表现为「所有渠道绑定失败」的无指向 502。
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def load_migration_module(name: str):
    """按仓库相对路径加载 scripts/migrations/<name>.py（sys.modules 缓存）。"""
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
    # 95 轮 R2：exec 成功后才登记 sys.modules——首次执行抛错时条目不残留，
    # 二次调用重抛同一加载错误（而非半初始化模块的 AttributeError）。
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    sys.modules[name] = module
    return module
