import hashlib
import pathlib
import re
import subprocess

import pytest

SHELL = pathlib.Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell"
LOCALES = SHELL / "locales"


# 2026-12-23（复审）：locales/{zh,en}/admin.json 新增 system_llm.*（64 键
# ×2 语言）与 error.FORBIDDEN，语言包指纹变化，四页 cacheVer 同步抬档。
# 2026-12-24（rebase 到 dev 880a3605 并集）：dev 侧 runtimes 词条与 PR 侧 events 词条并集，四页 cacheVer 再抬一档（index 277→278 / admin 20261224-3→-4 / register,forgot 230→231），重算指纹。
# 2026-12-24（同步 dev 65786e0183）：dev 侧语言包改动与本次 admin 词条并集成一棵树，
# 四页 cacheVer 再抬一档（index 283→284 / admin -9→-10 / register,forgot 236→237），重算指纹。
LOCALE_FINGERPRINT = '3582edb4a6b39dc5'
# 页面 → (当前 cacheVer, 历史下界=base 分支 arch-weekly-11 取值)
# 2026-12-04 D1：#5462/#5515 语言包新增词条（chat.plugin.*/plugins.deeplink_not_found/
# skills.scene_apply_guide.*）入库后指纹变化，四页 cacheVer 同步抬档。
# 2026-12-08：#5486 followup 同款抬档（162→163 / 20261208-6→-7 / 124→125×2）。
# 2026-12-11：#3467 组织升级轮询到期文案 detail.upgrade_pending 入库（179 / 20261211-1 / 139×2）。
# 2026-12-10：devbox 卡退役 llm_missing_short 词条（zh/en 各删一键）——删除型变更，
# 旧缓存里多出的 key 不再被引用，cacheVer 取 dev 侧 12-11 抬档值即可。
# 2026-12-17：#7105 events 词条（fail_*_hint / btn_contact_human）改动入库，四页同步抬档。
# 2026-12-19：需求列表分页改用 TinyVUE 外观（tasks.pager.* 词条），四页同步抬档。
# 2026-12-19：知识列表分页器新增 knowledge.pagination_total 词条，四页同步抬档。
# 2026-12-19：知识概览去掉未关联统计卡，删除 knowledge.stats_unlinked 词条，四页同步抬档。
# 2026-12-19：Loop 卡片环形图新增 skills.ring_* 词条，四页同步抬档。
# 2026-12-20：事件工具栏搜索占位与按钮文案改为「检索事件…」「查找」，四页同步抬档。
# 2026-12-20：能效首卡拆出「净流入」与「头条：」词条，四页同步抬档。
# 2026-12-20：精选 Loop 新增换一换词条、仓库在用补量词「个」，四页同步抬档。
# 2026-12-20：技能市场卡片新增「个 Loop / 仓库在用」计数词条，「全部 Agent」「查找技能」文案对齐原型，四页同步抬档。
# 2026-12-20：技能市场分页器改为 TinyVUE 外观，新增 skills.pager_* 词条，四页同步抬档。
# 2026-12-20：Loop 详情返回按钮文案改为「返回」，四页同步抬档。
# 2026-12-20：插件市场分页器改为 TinyVUE 外观，新增 plugins.pager_* 词条，四页同步抬档。
# 2026-12-20：插件详情返回按钮文案改为「返回」，四页同步抬档。
# 2026-12-20：运行时引擎列表新增分页器词条（runtimes.pager.*），四页同步抬档。
# 2026-12-20：复制 Loop 按钮文案改为「复制Loop」/「Copy Loop」，详情面包屑新增 loop_detail，四页同步抬档。
# 2026-12-20：Loop 环图三阶段英文文案改为 Planner / Generactor / Validator，四页同步抬档。
# 2026-12-20：Loop 卡片环心类别词新增 ring_center_ops（按领域显示 研发/运营），四页同步抬档。
# 2026-12-21：工作台文案统一把「场景」改称「Loop」，四页同步抬档。
# 2026-12-22：工作台页面级空态新增空态/搜索无结果文案，四页同步抬档。
# 2026-12-22：知识页新增按钮文案前加 +，四页同步抬档。
# 2026-12-22：对话页助手名称新增 workbench.assistant 词条，四页同步抬档。
# 2026-12-23：Loop 阶段文案去掉「需求」前缀（理解/实施/验证），四页同步抬档。
# 2026-12-23 轮1219-2 第3次吸收：dev 10ae4865ce（Loop 卡片/表格视图）合入后与
# 本轮 1219-2 词条并集成一棵树（双侧独立抬档，并集再抬一档），重算指纹。
# 2026-12-24（同步 dev e260c6bee3 基线）：dev 侧 269/…-3/222 与 PR 侧 271/…-7/224 的
# 语言包并集成一棵树（双侧独立抬档 → 并集再抬一档）：index 271→272 / admin -7→-8 /
# register,forgot 224→225，并重算 LOCALE_FINGERPRINT。
# 2026-12-23：本轮 admin 全局 Worker 合入后 locales 相对 dev 2306b9b468 变化，
# 四页 cacheVer 均相对 dev 侧抬一档（index 269→270 / admin -5→-6 / register,forgot 222→223）。
# 2026-12-24（D1 全量迁移）：adminGlobalWorkersText.js 的 459 条 zh/en 文案迁进
# locales/{zh,en}/admin.json 的 admin.global_workers.*，并顺带修掉 organizations.json
# add_member 的两处重复键（删除被后写覆盖的死词条，语义不变）——语言包指纹变化，
# 四页 cacheVer 同步抬档：index 272→273 / admin 20261223-8→-9 / register,forgot 225→226。
# 2026-12-24（补齐未迁移词条）：dashboard/pipeline 补 4 个漏登记 key，四页再抬一档
# （index 273→274 / admin -9→-10 / register,forgot 226→227），重算指纹。
# 2026-12-24：管理台 system_llm/global_workers 面板残留硬编码文案迁入语言包，四页再抬一档
# （index 274→275 / admin -10→-11 / register,forgot 227→228），重算指纹。
# 2026-12-24：英文项目卡片无托管权限文案缩短，四页再抬一档
# （index 280→281 / admin -6→-7 / register,forgot 233→234），重算指纹。
# 2026-12-24：英文模板分类改为简洁筛选名并补「云原生开发 / IaC 开发」词条，
# 四页再抬一档（index 281→282 / admin -7→-8 / register,forgot 234→235），重算指纹。
# 2026-12-24（rebase dev-cdd-protal 到 dev 并集）：语言包内容与父提交合并后变化，四页 cacheVer 再抬一档
# （index 282→283 / admin 20261224-8→-9 / register,forgot 235→236），指纹不变。
# 2026-12-25：Runtimes 设备卡片新增「已下线」折叠词条、沙箱模板列表新增「无引擎」警示词条，
# runtimes.json/sandbox.json 指纹变化，四页再抬一档（index 289→290 / admin -15→-16 / register,forgot 242→243）。
# 2026-12-25：管理台 401/403 语义分离，admin.json 修正 auth_expired_hint 文案，四页再抬一档
# （index 285→286 / admin 20261224-11→-12 / register,forgot 238→239），重算指纹。
CACHE_VER = {
    'index.html': ('292', '53'),
    'admin.html': ('20261224-18', '20261114-23'),
    'register.html': ('245', '45'),
    'forgot.html': ('245', '45'),
}
PAGE_PATTERN = {
    "index.html": r"__I18N_CACHE_VER__\s*=\s*['\"]([^'\"]+)['\"]",
    "admin.html": r"I18N\.init\(\s*['\"]([^'\"]+)['\"]\s*\)",
    "register.html": r"__I18N_CACHE_VER__\s*=\s*['\"]([^'\"]+)['\"]",
    "forgot.html": r"__I18N_CACHE_VER__\s*=\s*['\"]([^'\"]+)['\"]",
}


def locale_fingerprint() -> str:
    h = hashlib.sha256()
    for lang in ("zh", "en"):
        for f in sorted((LOCALES / lang).glob("*.json")):
            h.update(f"{lang}/{f.name}:".encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:16]


def version_rank(v: str) -> tuple:
    m = re.fullmatch(r"(\d{8})-(\d+)", v)
    if m:
        return (0, int(m.group(1)), int(m.group(2)))
    if re.fullmatch(r"\d+", v):
        return (1, int(v), 0)
    raise AssertionError(f"无法解析的 cacheVer: {v!r}（只允许纯数字或 YYYYMMDD-N）")


def page_cache_ver(page: str) -> str:
    html = (SHELL / page).read_text(encoding="utf-8")
    m = re.search(PAGE_PATTERN[page], html)
    assert m, f"{page} 未找到 cacheVer（i18n 语言包 URL 缓存键缺失）"
    return m.group(1)


def test_locale_fingerprint_matches_recorded():
    actual = locale_fingerprint()
    assert actual == LOCALE_FINGERPRINT, (
        f"locales 内容指纹变化（记录的 {LOCALE_FINGERPRINT} vs 实际 {actual}）："
        "语言包已改动 → 请 bump 四个页面的 cacheVer，并把本文件 LOCALE_FINGERPRINT "
        "改成新指纹（同一次提交）"
    )


def test_pages_keep_i18n_early_start_logic():
    for page in ("index.html", "register.html", "forgot.html"):
        html = (SHELL / page).read_text(encoding="utf-8")
        assert "classList.add('i18n-loading')" in html, (
            f"{page} 丢失 i18n 早启隐藏逻辑（i18n-loading 注入点），"
            "请还原 lang 探测 IIFE——只留 cacheVer 赋值会让非 zh 用户首帧闪原文")


def test_locale_change_bumps_index_cachever():
    REPO_ROOT = SHELL.parent.parent.parent.parent

    def _git(*args) -> bytes:
        r = subprocess.run(["git", "-C", str(REPO_ROOT), *args],
                           capture_output=True)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "ignore")[:200])
        return r.stdout

    try:
        head = _git("rev-parse", "HEAD").decode().strip()
        parents = _git("rev-list", "--parents", "-n", "1", "HEAD").decode().split()[1:]
    except Exception as e:
        pytest.skip(f"浅克隆 / 无 git 环境跳过: {e}")
    if not parents:
        pytest.skip("无前一提交可对比")

    def _fp_at(commit: str) -> str:
        h = hashlib.sha256()
        for lang in ("zh", "en"):
            listed = _git("ls-tree", "-r", "--name-only", commit,
                          f"src/api/frontend/shell/locales/{lang}").decode().splitlines()
            for name in sorted(n for n in listed if n.endswith(".json")):
                h.update(f"{lang}/{name.rsplit('/', 1)[-1]}:".encode())
                h.update(_git("show", f"{commit}:{name}"))
        return h.hexdigest()[:16]

    def _ver_at(commit: str) -> dict:
        ranks = {}
        for page, pattern in PAGE_PATTERN.items():
            try:
                html = _git("show", f"{commit}:src/api/frontend/shell/{page}").decode("utf-8")
            except RuntimeError:
                continue
            m = re.search(pattern, html)
            if m:
                ranks[page] = version_rank(m.group(1))
        assert ranks, f"commit {commit[:9]}: 四页均未读到 cacheVer"
        return ranks

    v_head = _ver_at(head)
    assert isinstance(v_head, dict) and len(v_head) == len(PAGE_PATTERN), (
        f"逐页 rank 必须覆盖全部四页，实得 {sorted(v_head)}")
    head_files = []
    for lang in ("zh", "en"):
        listed = _git("ls-tree", "-r", "--name-only", head,
                      f"src/api/frontend/shell/locales/{lang}").decode().splitlines()
        head_files += [n for n in listed if n.endswith(".json")]
    assert head_files, (
        "守卫自证失败：_fp_at 的 ls-tree 未列出任何语言包 json（cwd 或 pathspec 错误）"
        "——指纹恒等空转，本守卫不具备检出能力（QA round-6 条件②）")
    fp_head = _fp_at(head)
    for parent in parents:
        if _fp_at(parent) == fp_head:
            continue
        v_parent = _ver_at(parent)
        lagged = [page for page, rank in v_head.items()
                  if page in v_parent and rank <= v_parent[page]]
        assert not lagged, (
            f"语言包内容相对 {parent[:9]} 发生变化但 {', '.join(lagged)} 的 i18n "
            f"cacheVer 未抬升（逐页 parent rank={ {p: v_parent[p] for p in lagged} } -> "
            f"head rank={ {p: v_head[p] for p in lagged} }）——浏览器会继续吃旧缓存，"
            "新增 key 取不到（QA D1 盲区，逐页四页均需抬档）")


def test_page_cache_ver_is_current_and_monotonic():
    bad = []
    for page, (current, floor) in CACHE_VER.items():
        got = page_cache_ver(page)
        if got != current:
            bad.append(f"{page}: 登记={current} 实际={got}（改过就同步本文件）")
        elif version_rank(got) < version_rank(floor):
            bad.append(f"{page}: 倒退 实际={got} < 下界={floor}（只升不降）")
    assert not bad, "i18n 语言包 cacheVer 校验失败: " + "; ".join(bad)


I18N_JS_VER = ('20261120-5', '20261114-23')


def test_i18n_js_script_version_monotonic():
    current, floor = I18N_JS_VER
    bad = []
    for page in CACHE_VER:
        html = (SHELL / page).read_text(encoding="utf-8")
        vers = set(re.findall(r"i18n\.js\?v=([0-9A-Za-z.\-]+)", html))
        if vers != {current}:
            bad.append(f"{page}: i18n.js?v={sorted(vers) or '缺失'}，登记={current}")
        elif version_rank(current) < version_rank(floor):
            bad.append(f"{page}: 倒退 {current} < {floor}")
    assert not bad, "i18n.js 脚本版本校验失败: " + "; ".join(bad)


def test_locale_url_carries_cache_ver():
    js = (SHELL / "js" / "i18n.js").read_text(encoding="utf-8")
    assert "/static/locales/" in js, "i18n.js 语言包基址不在 /static/locales/"
    assert re.search(r"'\?v='\s*\+\s*_cacheVer|_cacheVer\s*\?\s*'\?v=", js), (
        "i18n.js 未把 _cacheVer 拼到语言包 URL 上，cacheVer 不生效"
    )
