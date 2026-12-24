import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
BASE = ROOT / "src/api/frontend/app/src/views/components/AdminGlobalWorkers"
MAIN = ROOT / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"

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
    bad = {}
    for name in GW_COMPOSABLES:
        text = (COMPOSABLES / name).read_text(encoding="utf-8")
        assigned = set(re.findall(r"^\s*([A-Za-z_$][\w$]*Timer)\s*=", text, re.M))
        declared = set(re.findall(r"\b(?:let|const|var)\s+([A-Za-z_$][\w$]*)\b", text))
        miss = sorted(assigned - declared)
        if miss:
            bad[name] = miss
    assert not bad, f"composable 定时器变量未声明（运行 ReferenceError）: {bad}"
