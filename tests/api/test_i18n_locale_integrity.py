"""i18n 语言包完整性守卫 + Global Workers 页面词条引用守卫（D1 全量迁移配套）。

背景：Global Workers 页 459 条 zh/en 文案曾被整体抽进
`src/api/frontend/app/src/lib/adminGlobalWorkersText.js`（内联 zh/en 表）。当时
中文棘轮只扫 `app/src/{views,pages}/*.vue`（不递归、不扫 .js），看不见那个文件里的
437 处中文——把中文搬出扫描面就等于绕过守卫。本单把词条全量迁进
`shell/locales/{zh,en}/admin.json` 的 `admin.global_workers.*`，并由本文件兜住三件事：

1. zh/en 语言包**递归** key 集完全一致。`I18N.t` 在 en 缺键时静默回退 zh，英文界面
   会直接显示中文——「只写 zh」必须被拦成红；
2. 语言包里没有重复键、没有空值。JSON 和对象字面量一样是「后写覆盖前写」，
   重复登记等于静默改文案 / 改基线；空值等于漏翻；
3. 页面（含拆分组件与 page-private composable）里 `tr()` / `t()` 引用的
   `admin.global_workers.*` 词条必须在 zh/en 两个语言包里都存在——语言包棘轮只守
   「内容变要 bump 版本」，不守「代码用到的 key 是否存在」。

工具链口径（以现网实现为准，不照抄设计文档）：语言包实际落在
`src/api/frontend/shell/locales/{zh,en}/<module>.json`，由 `shell/js/i18n.js` 以
`/static/locales/<lang>/<module>.json?v=<cacheVer>` 加载（磁盘路径 ≠ URL 前缀）；
设计文档里写的 `src/api/static/locales/` 是迁移前路径，已不生效。
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCALES = ROOT / "src" / "api" / "frontend" / "shell" / "locales"
APP = ROOT / "src" / "api" / "frontend" / "app" / "src"
LANGS = ("zh", "en")

GW_NS = "admin.global_workers"
GW_PAGE = APP / "views" / "AdminGlobalWorkersTabs.vue"
GW_SPLIT = APP / "views" / "components" / "AdminGlobalWorkers"
# 页面 + 拆分产物 + 页面私有 composable：同一个 tr() 短键 API 的作用域。
# 拆分只是把区块搬进子组件 / display.js / composables，命名空间不变，
# 因此引用扫描面必须覆盖整页源集合，否则短键引用会漏检。
GW_SOURCES = (
    GW_PAGE,
    APP / "views" / "components" / "ProviderTable.vue",
    APP / "views" / "components" / "WorkerTable.vue",
    APP / "views" / "components" / "ValidationBadge.vue",
    APP / "composables" / "useGlobalWorkersState.js",
    APP / "composables" / "useGlobalWorkersApi.js",
    APP / "composables" / "useGlobalWorkersData.js",
    APP / "composables" / "useGlobalWorkersActions.js",
    GW_SPLIT / "display.js",
) + tuple(sorted(GW_SPLIT.glob("*.vue")))

# 英文「个/条」计数后缀留空是刻意的（zh = " 个"，en 无后缀），不是漏翻。
ALLOWED_EMPTY = {("en", "sandbox.json", "sbx.count_suffix")}

# key 形态：小写 snake_case，允许点分（点分 = 全限定 key，必须落在本页命名空间下）。
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*$")


def _packs() -> dict:
    """{lang: {module: data}}——直接读磁盘上的语言包 JSON。"""
    return {
        lang: {p.stem: json.loads(p.read_text(encoding="utf-8"))
               for p in sorted((LOCALES / lang).glob("*.json"))}
        for lang in LANGS
    }


def _leaf_keys(obj: dict, prefix: str = "") -> dict:
    out: dict = {}
    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(_leaf_keys(value, path))
        else:
            out[path] = value
    return out


# ── 1. zh/en 递归 key 集一致 ─────────────────────────────────────────────────
def test_zh_and_en_packs_share_the_same_module_list():
    zh = sorted(p.name for p in (LOCALES / "zh").glob("*.json"))
    en = sorted(p.name for p in (LOCALES / "en").glob("*.json"))
    assert zh, f"没扫到语言包（{LOCALES} 布局变了，守卫会假绿）"
    assert zh == en, f"zh/en 模块文件不一致：仅 zh={sorted(set(zh) - set(en))} " \
                     f"仅 en={sorted(set(en) - set(zh))}"


def test_zh_and_en_key_sets_match_recursively():
    packs = _packs()
    problems = []
    for module in sorted(packs["zh"]):
        zh = set(_leaf_keys(packs["zh"][module]))
        en = set(_leaf_keys(packs["en"][module]))
        missing_en = sorted(zh - en)
        missing_zh = sorted(en - zh)
        if missing_en:
            problems.append(f"{module}.json 缺 en: {missing_en[:8]}（共 {len(missing_en)}）")
        if missing_zh:
            problems.append(f"{module}.json 缺 zh: {missing_zh[:8]}（共 {len(missing_zh)}）")
    assert not problems, "zh/en 语言包 key 集不一致（en 缺键会被 t() 静默回退成中文）: " \
                         + "; ".join(problems)


# ── 2. 无重复键、无空值 ──────────────────────────────────────────────────────
def test_locale_packs_have_no_duplicate_keys():
    problems = []

    for lang in LANGS:
        for path in sorted((LOCALES / lang).glob("*.json")):
            duplicates = []

            def hook(pairs, _file=f"{lang}/{path.name}"):
                keys = [k for k, _ in pairs]
                for key in keys:
                    if keys.count(key) > 1 and (key, _file) not in duplicates:
                        duplicates.append((key, _file))
                return dict(pairs)

            json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=hook)
            problems.extend(f"{_file}: {key}" for key, _file in duplicates)

    assert not problems, (
        "语言包出现重复键（JSON 后写覆盖前写 = 静默改文案 / 改基线）: "
        + ", ".join(sorted(set(problems)))
    )


def test_locale_packs_have_no_empty_values():
    problems = []
    for lang in LANGS:
        for path in sorted((LOCALES / lang).glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            for key, value in _leaf_keys(data).items():
                if not isinstance(value, str):
                    problems.append(f"{lang}/{path.name}:{key} 非字符串（{type(value).__name__}）")
                elif not value.strip() and (lang, path.name, key) not in ALLOWED_EMPTY:
                    problems.append(f"{lang}/{path.name}:{key} 空值")
    assert not problems, "语言包出现空值/非字符串（空值等于漏翻）: " + ", ".join(problems)


# ── 3. 代码引用 admin.global_workers.* 必须两包都有 ─────────────────────────
def _call_keys(text: str) -> list:
    """抓 t()/tr() 的第一个实参里的字符串字面量（支持三元分支，忽略 params 对象）。"""
    keys = []
    for match in re.finditer(r"\bt(?:r)?\(", text):
        i = match.end()
        depth = 1
        while i < len(text) and depth:
            ch = text[i]
            if ch in "'\"":
                quote = ch
                j = i + 1
                start = j
                while j < len(text) and text[j] != quote:
                    if text[j] == "\\":
                        j += 1
                    j += 1
                # 拼接出来的动态 key（tr('worker_' + x)）只取到前缀，不能当词条断言
                joined_before = text[:i].rstrip().endswith("+")
                joined_after = text[j + 1:].lstrip().startswith("+")
                if depth == 1 and not joined_before and not joined_after:
                    keys.append(text[start:j])
                i = j + 1
                continue
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif ch == "," and depth == 1:
                break  # 第一实参结束（params/兜底串都不是 key）
            i += 1
    return keys


def _used_global_worker_keys() -> set:
    """把短键按 useI18n('admin.global_workers') 解析成全限定 key。"""
    used: set = set()
    for path in GW_SOURCES:
        if not path.exists():
            continue
        for literal in _call_keys(path.read_text(encoding="utf-8")):
            if not _KEY_RE.match(literal):
                continue  # 非 key 形态（文案/类名）跳过
            if "." in literal:
                if literal.startswith(GW_NS + "."):
                    used.add(literal[len(GW_NS) + 1:])
            else:
                used.add(literal)
    return used


def test_global_workers_page_uses_locale_namespace():
    page = GW_PAGE.read_text(encoding="utf-8")
    assert "useI18n('admin.global_workers')" in page, (
        "页面必须用 useI18n('admin.global_workers') 声明命名空间（与 AdminSystemLlm 的 "
        "admin.system_llm.* 同款写法）——否则短键解析不到本页词条")
    assert "const UI_TEXT" not in page, "页面不得再内联 zh/en 文案表"


def test_global_workers_copy_is_not_hidden_in_a_js_table():
    legacy = APP / "lib" / "adminGlobalWorkersText.js"
    assert not legacy.exists(), (
        "lib/adminGlobalWorkersText.js 必须删除：文案留在 .js 内联表里会绕开"
        "中文棘轮（它只扫 views/pages/components/lib 的源，不扫语言包）")
    assert "adminGlobalWorkersText" not in GW_PAGE.read_text(encoding="utf-8")


def test_global_workers_referenced_keys_exist_in_both_packs():
    packs = _packs()
    zh = packs["zh"]["admin"]["global_workers"]
    en = packs["en"]["admin"]["global_workers"]
    used = _used_global_worker_keys()
    assert len(used) > 150, (
        f"只扫到 {len(used)} 个 admin.global_workers.* 引用——正则或调用点写法变了，"
        "守卫会假绿")

    missing_zh = sorted(k for k in used if k not in zh)
    missing_en = sorted(k for k in used if k not in en)
    assert not missing_zh, f"代码引用了 zh/admin.json 不存在的词条: {missing_zh}"
    assert not missing_en, f"代码引用了 en/admin.json 不存在的词条: {missing_en}"

    blank = sorted(k for k in used if not str(zh[k]).strip() or not str(en[k]).strip())
    assert not blank, f"页面在用的词条出现空值（等于漏翻）: {blank}"