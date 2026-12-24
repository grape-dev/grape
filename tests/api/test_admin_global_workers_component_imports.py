"""拆分组件守卫：模板里用到的 PascalCase 组件必须在同一文件 import。

回归背景（2026-12-24 实测）：AdminGlobalWorkersTabs 拆分后，ProviderList/WorkerList
模板用了 <ProviderTable>/<WorkerTable> 但没 import。Vue 把未知标签当原生元素，
运行时静默不渲染表格 —— 页面结构正常但"没有数据"，而现有静态守卫只查源码文本，
抓不到这类"缺 import"，因此在 UI 上表现为 providers/workers 页签空表。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
BASE = ROOT / "src/api/frontend/app/src/views/components/AdminGlobalWorkers"
MAIN = ROOT / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"

# Vue 内置/全局可用标签，不需要 import
ALLOW = {"Teleport", "Transition", "TransitionGroup", "KeepAlive", "Suspense"}


def _missing(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    tags = {m.group(1) for m in re.finditer(r"<([A-Z][A-Za-z0-9]+)", text)}
    imports = {m.group(1) for m in re.finditer(r"import\s+(\w+)\s+from", text)}
    return tags - imports - ALLOW


def test_split_components_import_every_used_component():
    bad = {}
    for p in list(BASE.glob("*.vue")) + [MAIN]:
        miss = _missing(p)
        if miss:
            bad[p.name] = sorted(miss)
    assert not bad, f"模板组件缺少 import（Vue 会静默不渲染）: {bad}"
