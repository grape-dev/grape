import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
LOCALES = ROOT / "src" / "api" / "frontend" / "shell" / "locales"
VIEWS = ROOT / "src" / "api" / "frontend" / "app" / "src" / "views"

_KEY = re.compile(r"t\(\s*'page\.([a-z0-9_]+)'")
_LOCKED_ERROR_CODES = ("ADMIN_AUTH_UNAVAILABLE", "ADMIN_REAUTH_REQUIRED", "ADMIN_REAUTH_FAILED")


def _locale_page_keys(lang: str) -> set[str]:
    data = json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))
    return set((data.get("page") or {}).keys())


def _used_page_keys() -> dict[str, list[str]]:
    used: dict[str, list[str]] = {}
    for vue in sorted(VIEWS.glob("*.vue")):
        for m in _KEY.finditer(vue.read_text(encoding="utf-8")):
            used.setdefault(m.group(1), []).append(vue.name)
    return used


def test_every_page_key_in_view_exists_in_both_locales():
    used = _used_page_keys()
    assert used, "视图里没扫到 page.* key——正则或目录布局变了，守卫会假绿"

    for lang in ("zh", "en"):
        have = _locale_page_keys(lang)
        missing = {k: sorted(set(v)) for k, v in used.items() if k not in have}
        assert not missing, (
            f"{lang}/admin.json 缺少视图在用的 page.* 词条（缺失时 t() 静默回退中文兜底，"
            f"英文界面会显示中文）：{json.dumps(missing, ensure_ascii=False)}"
        )


def test_admin_auth_error_codes_have_locale_text():
    problems = []
    for lang in ("zh", "en"):
        data = json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))
        error = data.get("error") or {}
        for code in _LOCKED_ERROR_CODES:
            value = error.get(code)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{lang}/admin.json error.{code}")
    assert not problems, (
        "admin.json 缺少错误码词条（AdminView 的 errMsg 用 t('error.' + code)，"
        f"缺词条会显示裸 key）：{problems}"
    )
