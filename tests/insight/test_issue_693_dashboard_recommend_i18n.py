import json
import os
import re

import pytest

_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")

REQUIRED_KEYS = (
    "recommend_load_failed",
    "recommend_no_scenes",
    "recommend_scenes_loading",
)


def _read_file(rel_path):
    full = os.path.join(_STATIC_DIR, rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()


def _load_locale(lang):
    return json.loads(_read_file(f"locales/{lang}/dashboard.json"))


class TestDashboardRecommendI18nKeys:

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_t1_01_required_keys_exist(self, lang):
        locale = _load_locale(lang)
        missing = [k for k in REQUIRED_KEYS if k not in locale]
        assert not missing, (
            f"locales/{lang}/dashboard.json 缺失智能推荐文案键: {missing}"
        )

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_t1_02_required_keys_have_nonempty_text(self, lang):
        locale = _load_locale(lang)
        for k in REQUIRED_KEYS:
            assert locale.get(k), f"locales/{lang}/dashboard.json 的 {k} 文案为空"


class TestLocaleParity:

    def test_t2_01_zh_en_key_sets_identical(self):
        zh = _load_locale("zh")
        en = _load_locale("en")
        assert set(zh.keys()) == set(en.keys()), (
            "zh/en dashboard.json 键集合不一致"
        )


class TestDashboardsJsConsumesKeys:

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t3_01_dashboard_js_references_required_keys(self):
        src = _read_file("js/pages/dashboard.js")
        for k in REQUIRED_KEYS:
            assert f"I18N.t('dashboard.{k}')" in src, (
                f"dashboard.js 已不再引用 dashboard.{k}——若为有意移除，应同步清理本测试"
            )
