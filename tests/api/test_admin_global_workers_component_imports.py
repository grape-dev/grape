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


VUE_APIS = (
    "ref", "reactive", "computed", "nextTick", "watch", "watchEffect",
    "onMounted", "onBeforeUnmount", "onUnmounted", "provide", "inject",
    "shallowRef", "toRef", "toRefs", "unref",
)
COMPOSABLES = ROOT / "src/api/frontend/app/src/composables"
GW_COMPOSABLES = ("useGlobalWorkersData.js", "useGlobalWorkersActions.js")


def test_global_workers_composables_import_used_vue_apis():
    """composable 用到的 Vue API 必须在 vue import 里；漏 import 构建不报错、运行炸 ReferenceError。"""
    bad = {}
    for name in GW_COMPOSABLES:
        text = (COMPOSABLES / name).read_text(encoding="utf-8")
        imported: set[str] = set()
        for m in re.finditer(r"import\s*\{([^}]*)\}\s*from\s*['\"]vue['\"]", text):
            imported |= {x.strip().split(" as ")[0].strip()
                         for x in m.group(1).split(",") if x.strip()}
        used = {api for api in VUE_APIS
                if re.search(r"(?<![\w$.])" + api + r"\s*\(", text)}
        miss = sorted(used - imported)
        if miss:
            bad[name] = miss
    assert not bad, f"composable 使用了未 import 的 Vue API（运行 ReferenceError）: {bad}"


def test_global_workers_composables_declare_timer_state():
    """模块状态定时器必须先声明再赋值；globby 赋值会把严格模式模块直接抛 ReferenceError。"""
    bad = {}
    for name in GW_COMPOSABLES:
        text = (COMPOSABLES / name).read_text(encoding="utf-8")
        assigned = set(re.findall(r"^\s*([A-Za-z_$][\w$]*Timer)\s*=", text, re.M))
        declared = set(re.findall(r"\b(?:let|const|var)\s+([A-Za-z_$][\w$]*)\b", text))
        miss = sorted(assigned - declared)
        if miss:
            bad[name] = miss
    assert not bad, f"composable 定时器变量未声明（运行 ReferenceError）: {bad}"
