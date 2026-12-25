import hashlib
import pathlib
import re
import subprocess

import pytest

SHELL = pathlib.Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell"
LOCALES = SHELL / "locales"











LOCALE_FINGERPRINT = 'cc52a3f78011a200'






















































CACHE_VER = {
    'index.html': ('290', '53'),
    'admin.html': ('20261224-16', '20261114-23'),
    'register.html': ('243', '45'),
    'forgot.html': ('243', '45'),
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
