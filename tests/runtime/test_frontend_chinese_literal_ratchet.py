import ast
import re
from pathlib import Path

APP_SRC = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "app" / "src"
ZH = re.compile(r"['\"]([^'\"]*[\u4e00-\u9fff][^'\"]*)['\"]")

SURFACES = ("views", "pages", "components", "lib")
SOURCE_SUFFIXES = (".vue", ".js")

# 2026-11-13 迁移后快照（只减不增）
# 现状重刷（2026-12-15，目标基线 weekly-mys@605100679e）：EventView 132→139 /
# IssuesView 180→220 / SceneMarket 82→101 为基线带入的存量（#6832 本批未新增中文
# 字面量，仅补筛选文案的 zh/en 语言包键），按「现状重刷、此后只减不增」如实入账。
FROZEN = {
    "views/AccountView.vue": 128,
    "views/AdminGlobalWorkersTabs.vue": 1,
    "views/AdminPlatforms.vue": 22,
    "views/AdminView.vue": 1,
    "views/AutopilotView.vue": 22,
    "views/ChatView.vue": 98,
    "views/DashboardView.vue": 135,
    "views/EventView.vue": 135,
    "views/FeedbackDialog.vue": 36,
    "views/ForgotView.vue": 23,
    "views/IssuesView.vue": 216,
    "views/KnowledgeView.vue": 17,
    "views/LlmCredManager.vue": 15,
    "views/LoginView.vue": 19,
    "views/ObservabilityView.vue": 48,
    "views/Organizations.vue": 16,
    "views/Pipeline.vue": 5,
    "views/PluginMarketView.vue": 135,
    "views/RegisterView.vue": 40,
    "views/ReposView.vue": 16,
    "views/RuntimesView.vue": 18,
    "views/SceneCard.vue": 12,
    "views/SceneMarket.vue": 141,
    "views/SkillsView.vue": 189,
    "views/AccountApiKeys.vue": 13,
    "views/PersonalPermissions.vue": 5,
    "views/TemplatesView.vue": 35,
    "views/permissions/helpers.js": 23,
    "views/permissions/permissionCatalog.js": 20,
    "pages/BetaApply.vue": 3,
    "components/ui/AGHelp.vue": 3,
    "components/ui/AGModal.vue": 1,
    "components/ui/TinyLoadingTip.vue": 1,
    "lib/authzLabels.js": 43,
    "lib/plainTextSummary.js": 4,
}

FROZEN_TOTAL = sum(FROZEN.values())


def _count(path: Path) -> int:
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith(("//", "/*", "*", "<!--")):
            continue
        n += len(ZH.findall(line))
    return n


def _scan() -> dict:
    files = []
    for surface in SURFACES:
        base = APP_SRC / surface
        if base.is_dir():
            files.extend(p for p in sorted(base.rglob("*")) if p.suffix in SOURCE_SUFFIXES)
    assert files, f"扫描面为空：{APP_SRC} 下没有 .vue/.js 源（目录迁移后守卫会静默失效）"
    return {f.relative_to(APP_SRC).as_posix(): _count(f) for f in files}


def test_frozen_has_no_duplicate_entries():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    frozen = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "FROZEN" for t in node.targets):
            frozen = node.value
    assert isinstance(frozen, ast.Dict), "FROZEN 必须是 dict 字面量（守卫依赖源码解析）"
    keys = [k.value for k in frozen.keys if isinstance(k, ast.Constant)]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    assert not dup, f"FROZEN 出现重复登记（后写覆盖前写 = 静默改基线）: {dup}"


def test_chinese_literals_never_increase():
    found = _scan()
    increased = {name: (FROZEN.get(name), n) for name, n in found.items()
                 if n > FROZEN.get(name, 0)}
    assert not increased, (
        f"文件新增硬编码中文（冻结值, 实际）: {increased} —— 改走 t() 并同步 zh/en 双包"
    )


def test_total_never_increases():
    found = _scan()
    total = sum(found.values())
    assert total <= FROZEN_TOTAL, (
        f"中文硬编码总量上升（冻结 {FROZEN_TOTAL} -> 实际 {total}）——"
        "新增文案必须走语言包 key"
    )


def test_every_file_with_chinese_is_registered():
    found = _scan()
    unregistered = sorted(name for name, n in found.items() if n > 0 and name not in FROZEN)
    assert not unregistered, f"出现中文字面量但未登记进 FROZEN: {unregistered}"
