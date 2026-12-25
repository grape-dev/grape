import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
VUE = REPO / "src" / "api" / "frontend" / "app" / "src" / "views" / "SkillsView.vue"
LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"

HUAWEI_KEYS = {
    "package_name", "loading_sub", "loading", "files_count", "back",
    "no_detail", "no_sub_skill", "no_content", "reference_docs",
}


_OV_SLOTS = ("scope", "steps", "products", "constraints", "review")


def _key_defaults() -> list[str]:
    text = VUE.read_text(encoding="utf-8")
    keys: list[str] = []
    m = re.search(r"const KEY_DEFAULTS = \{(.*?)\n\}", text, re.S)
    assert m, "SkillsView.vue 未找到 KEY_DEFAULTS"
    kd = re.findall(r"^\s{2}([a-z0-9_]+):", m.group(1), re.M)
    assert kd, "KEY_DEFAULTS 解析为空"
    keys += kd
    literals = re.findall(r"""tt2?\(['"]([a-z0-9_]+)['"]\)""", text)
    keys += [k for k, _ in ((l, 0) for l in literals)]
    keys += [f"ov_{s}" for s in _OV_SLOTS]
    seen, uniq = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k); uniq.append(k)
    return uniq


def _load(lang: str) -> dict:
    return json.loads((LOCALES / lang / "skills.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_key_defaults_resolvable_at_toplevel(lang: str) -> None:
    data = _load(lang)
    missing = [k for k in _key_defaults() if k not in data]
    assert not missing, (
        f"skills.json({lang}) 顶层缺 KEY_DEFAULTS key：{missing}——"
        "tt()/tt2() 按 skills.<key> 顶层查找（不进 huawei 子对象），"
        "缺失时英文界面会回落中文内联串（QA D1）"
    )
    bad_type = {k: data[k] for k in _key_defaults()
                if not isinstance(data[k], str)}
    assert not bad_type, f"skills.json({lang}) 顶层文案必须是字符串: {bad_type}"


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_huawei_namespace_frozen(lang: str) -> None:
    hw = _load(lang).get("huawei") or {}
    extra = sorted(set(hw) - HUAWEI_KEYS)
    assert not extra, (
        f"skills.json({lang}).huawei 出现新 key：{extra}——"
        "tt() 文案应放顶层（tt() 读不到 huawei.*），huawei 只服务 th() 的华为子技能文案"
    )
