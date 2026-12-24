"""前端中文字面量 ratchet（PR #1231 架构复审 BLOCKED-1 配套守卫）。

回归背景：account.js 一次新增 28 处硬编码中文用户可见文案（未走 I18N.t），
en 模式回落 zh——英文用户直接看到中文。本守卫把各文件的「非注释行中文字面量数」
冻结成只减不增的 ratchet：新增硬编码中文 = 红，须改走 t() 并同步 zh/en 双包。

扫描面（2026-12-24 D1 全量迁移，PR #4478 后续单）：
    src/api/frontend/app/src 下递归的 views/**、pages/**、components/**、lib/**，
    含 .vue 与 .js。此前只扫 {views,pages}/*.vue（不递归、不扫 lib/*.js），
    于是「把整页文案抽到 lib/adminGlobalWorkersText.js」可以把 437 处中文从守卫里
    整体搬走——中文没少，棘轮却变绿，那是绕过。本次收紧后：
      - 新扫描面在迁移前实测 2000 处，其中 lib/adminGlobalWorkersText.js 437 处
        （旧的非递归口径完全看不见）；
      - 该模块已全量迁进 shell/locales/{zh,en}/admin.json 的
        admin.global_workers.*（459 键）并删除，实测降到 1563（-437，-21.9%）；
      - 顺带把此前扫描面外的存量如实入账（2026-12-24 现状重刷）：
        lib/authzLabels.js 43、views/permissions/helpers.js 23、
        lib/plainTextSummary.js 4、components/ui/AGHelp.vue 3、
        components/ui/AGModal.vue 1、components/ui/TinyLoadingTip.vue 1。
    口径不变：任何文件超过登记值即红；新文件出现中文字面量必须显式登记。

FROZEN 键口径：相对 app/src 的 POSIX 路径（如 views/ChatView.vue）。
旧口径用 basename，四类目录里的同名文件会在字典里互相覆盖（后写覆盖前写 =
静默改基线）；改为全路径后 test_frozen_has_no_duplicate_entries 仍永久拦截
重复登记。语言包（shell/locales/**）不在扫描面内：那里的中文是「已迁移」的
正确载体，由 tests/api/test_i18n_locale_integrity.py 做 key 对齐与引用守卫。

豁免口径：注释行不计；语言切换按钮等基线存量计入冻结值（不新增即可）。
历史基线重刷（沿用既有「现状重刷、此后只减不增」做法）：2026-11-13 Vue 迁移、
2026-11-19 #3355、2026-11-30 #5002、2026-12-06 #6092/#6099、2026-12-15 基线并集、
2026-12-22 #7346/#7374、2026-12-23 PR #4478 变基去重等批次均已并入下表数值。
"""
import ast
import re
from pathlib import Path

APP_SRC = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "app" / "src"
ZH = re.compile(r"['\"]([^'\"]*[\u4e00-\u9fff][^'\"]*)['\"]")

# 扫描面：递归目录 + 源文件后缀（.vue 与 .js 同标准）。
SURFACES = ("views", "pages", "components", "lib")
SOURCE_SUFFIXES = (".vue", ".js")

# 2026-12-24 迁移后快照（只减不增）；键 = 相对 app/src 的 POSIX 路径。
FROZEN = {
    # ── views 根：页面级存量债务（只减不增） ──
    "views/AccountView.vue": 128,
    "views/AdminGlobalWorkersTabs.vue": 1,  # 唯一残留是仓库文档路径常量 docs/design/global-workers.md，非用户可见文案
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
    "views/SceneMarket.vue": 103,
    "views/SkillsView.vue": 189,
    "views/TemplatesView.vue": 35,
    # ── views/permissions：页面私有 helpers ──
    "views/permissions/helpers.js": 23,
    # ── pages：独立页 ──
    "pages/BetaApply.vue": 3,
    # ── components：共享组件（含 ui/ 子目录，此前只扫一层） ──
    "components/ui/AGHelp.vue": 3,
    "components/ui/AGModal.vue": 1,
    "components/ui/TinyLoadingTip.vue": 1,
    # ── lib：纯逻辑模块（此前完全不扫 .js，2026-12-24 起纳入） ──
    "lib/authzLabels.js": 43,
    "lib/plainTextSummary.js": 4,
}

# 迁移后总量（只减不增）：逐项冻结之外再锁一次总量，避免「这头降、那头涨」。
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
    """递归扫描 views/**、pages/**、components/**、lib/** 的 .vue 与 .js。

    键用相对路径而不是 basename：四个扫描面里同名文件（如 AGModal.vue 在
    components/ 与 views/components/）用 basename 会互相覆盖，等于静默改基线。
    """
    files = []
    for surface in SURFACES:
        base = APP_SRC / surface
        if base.is_dir():
            files.extend(p for p in sorted(base.rglob("*")) if p.suffix in SOURCE_SUFFIXES)
    assert files, f"扫描面为空：{APP_SRC} 下没有 .vue/.js 源（目录迁移后守卫会静默失效）"
    return {f.relative_to(APP_SRC).as_posix(): _count(f) for f in files}


def test_frozen_has_no_duplicate_entries():
    """FROZEN 里同一文件不得登记两次。

    dict 字面量是「后写覆盖前写」：同一文件写两行时，后一行会静默替换前一行的
    冻结值，diff 里看起来只是「又加了一行」，实际却改了基线（PR #4478 变基时
    ChatView / DashboardView / KnowledgeView / ObservabilityView / Organizations /
    ReposView / RuntimesView / SceneMarket 八个文件都是这种写法）。键改成相对路径
    之后仍需本断言：手写两条同名路径照样会静默覆盖。
    """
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
    """总量棘轮：单个文件降下来的额度不能被别处新增抵消。"""
    found = _scan()
    total = sum(found.values())
    assert total <= FROZEN_TOTAL, (
        f"中文硬编码总量上升（冻结 {FROZEN_TOTAL} -> 实际 {total}）——"
        "新增文案必须走语言包 key"
    )


def test_every_file_with_chinese_is_registered():
    found = _scan()
    # 登记口径：只有**出现中文字面量**的文件必须显式登记；计数归 0 的文件无需保留
    # 条目。回潮仍被拦：某文件从 0 涨到 n>0 时 FROZEN.get(name, 0)=0 < n，
    # test_chinese_literals_never_increase 立刻红——本断言不是第二道假门。
    unregistered = sorted(name for name, n in found.items() if n > 0 and name not in FROZEN)
    assert not unregistered, f"出现中文字面量但未登记进 FROZEN: {unregistered}"
