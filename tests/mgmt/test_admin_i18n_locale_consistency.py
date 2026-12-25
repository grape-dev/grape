import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SHELL = ROOT / "src/api/frontend/shell"
CJK = re.compile(r"[\u4e00-\u9fff]")

_CJK_ALLOWED_KEYS = {"login.lang_switch_zh", "language.zh", "lang.zh"}


def _walk(obj, prefix="", out=None):
    out = out if out is not None else {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            _walk(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(obj, str):
        out[prefix] = obj
    return out


def _load(path: Path) -> dict:
    return _walk(json.loads(path.read_text(encoding="utf-8")))


def _modules(lang: str):
    return sorted((SHELL / f"locales/{lang}").glob("*.json"))


def test_en_packs_have_no_chinese():
    bad = []
    for f in _modules("en"):
        for k, v in _load(f).items():
            if CJK.search(v) and k not in _CJK_ALLOWED_KEYS:
                bad.append(f"{f.name}:{k}={v[:40]}")
    assert not bad, f"en 语言包含中文（语言标错/误写）: {bad[:8]}"


def test_zh_en_key_sets_match_per_module():
    problems = []
    for f in _modules("zh"):
        en = SHELL / f"locales/en/{f.name}"
        if not en.exists():
            problems.append(f"{f.name}: 缺 en 语言包")
            continue
        zh_keys, en_keys = set(_load(f)), set(_load(en))
        if zh_keys != en_keys:
            problems.append(f"{f.name}: zh-only={sorted(zh_keys - en_keys)[:5]} en-only={sorted(en_keys - zh_keys)[:5]}")
    assert not problems, "zh/en 键集不一致: " + "; ".join(problems[:5])


def test_inline_pack_page_keys_exist_in_locales():
    text = (SHELL / "js/i18n.js").read_text(encoding="utf-8")
    inline = set()
    for m in re.finditer(r"page: \{(.*?)\n        \},", text, re.S):
        inline |= {k for k in re.findall(r"^\s+(\w+):", m.group(1), re.M)}
    assert inline, "未能解析 i18n.js 内联 page 段"
    zh = set(_load(SHELL / "locales/zh/admin.json").get("page", {}))
    zh_page = {k for k in zh if not k.startswith("page.") or "." not in k}
    zh_flat = json_deep_page_keys()
    orphan = inline - zh_flat
    assert not orphan, f"i18n.js 内联 page 键在语言包里不存在（孤儿键/拼写漂移）: {sorted(orphan)[:8]}"


def json_deep_page_keys():
    d = json.loads((SHELL / "locales/zh/admin.json").read_text(encoding="utf-8"))
    return set(d.get("page", {}))


def test_terminology_guard():
    zh = (SHELL / "locales/zh/admin.json").read_text(encoding="utf-8")
    en = (SHELL / "locales/en/admin.json").read_text(encoding="utf-8")
    assert "仓库平台" not in zh, "文案回潮：应使用「代码托管平台」"
    assert "可驱动" not in zh, "文案回潮：关系应表述为「可接入」"
    assert "Repo Platform" not in en, "en 回潮：应使用 Code Hosting Platform"
    assert "can drive" not in en, "en 回潮：关系应表述为 can access"

def test_inline_pack_language_direction():
    text = (SHELL / "js/i18n.js").read_text(encoding="utf-8")
    zh_start = text.index("    zh: {")
    en_start = text.index("    en: {", zh_start)
    zh_seg, en_seg = text[zh_start:en_start], text[en_start:]

    def page_kv(seg):
        i = seg.index("        page: {")
        j = seg.index("\n        },", i)
        return dict(re.findall(r'(\w+):\s*"([^"]*)"', seg[i:j]))

    zh, en = page_kv(zh_seg), page_kv(en_seg)
    assert zh and en, "未能解析内联 page 段"
    for key in ("sec_credential", "keep_hint", "save_creds", "enabled"):
        assert key in zh and key in en, f"内联包缺 {key}"
        assert CJK.search(zh[key]), f"zh 段 {key} 不是中文：{zh[key]!r}"
        assert not CJK.search(en[key]), f"en 段 {key} 含中文：{en[key]!r}"


def test_shell_script_cache_versions_bumped():
    html = (SHELL / "admin.html").read_text(encoding="utf-8")
    idx = (SHELL / "index.html").read_text(encoding="utf-8")
    shells = [(p.name, p.read_text(encoding="utf-8")) for p in sorted(SHELL.glob("*.html"))]
    for name, text in shells:
        m = re.search(r"i18n\.js\?v=([0-9]+-[0-9]+)", text)
        if m is None:
            continue
        ver = tuple(int(x) for x in m.group(1).split("-"))
        assert ver >= (20261114, 12), f"{name} 的 i18n.js 版本位回退/未 bump：{m.group(1)}"
    for name, text in shells:
        for m in re.finditer(r"auth\.js\?v=(\d+)", text):
            assert int(m.group(1)) >= 8, f"{name} 的 auth.js 版本位未随 I18N.init 改动 bump"
    init = re.search(r"I18N\.init\('([0-9]+-[0-9]+)'\)", html)
    assert init and tuple(int(x) for x in init.group(1).split("-")) >= (20261114, 12), \
        "admin.html 的语言包缓存键未 bump"


def test_every_configured_provider_has_a_localised_name():
    cfg = json.loads((ROOT / "configs/oauth-providers.json").read_text(encoding="utf-8"))
    providers = [k for k in cfg if not k.startswith("_")]
    assert providers, "configs/oauth-providers.json 里没解析到渠道"
    for lang in ("zh", "en"):
        pack = json.loads((SHELL / f"locales/{lang}/admin.json").read_text(encoding="utf-8"))
        names = pack.get("provider_name") or {}
        missing = [p for p in providers if not names.get(p)]
        assert not missing, f"{lang} 语言包缺 provider_name：{missing}"
