"""PR #4659 / QA 第 8 轮 D1 + CS1-17：复制到个人技能的失败文案必须可本地化。

守两件事（都被 QA 判过）：
1. 后端失败 detail 只回语言无关的 `message_key` + 空 `message_params`，不再把内部
   reason token 拼进界面文案；每个引擎侧会抛出的 reason 都登记到映射表。
2. 前端读的是 `e.detail.message_key`（api.js 的错误包装只挂 detail），
   不是恒不命中的 `e.message_key`。
"""
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
SKILLS_ROUTE = ROOT / "src/domains/mgmt/routes/skills.py"
PERSONAL = ROOT / "src/domains/mgmt/skill_personal.py"
VIEW = ROOT / "src/api/frontend/app/src/views/SkillsView.vue"
LOCALES = ROOT / "src/api/frontend/shell/locales"


def _engine_reasons() -> set:
    """skill_personal 里会回给上层的 reason 字面量（`_fail(x, "r")` 与 `_write_package` 返回）。"""
    src = PERSONAL.read_text(encoding="utf-8")
    out = set(re.findall(r'_fail\([^)]*?"([a-z_]+)"\)', src))
    out |= set(re.findall(r'return 0, "([a-z_]+)"', src))
    out.discard("")
    return out


def _fail_key_map() -> dict:
    src = SKILLS_ROUTE.read_text(encoding="utf-8")
    block = re.search(r"_COPY_TO_USER_FAIL_KEYS = \{(.*?)\}", src, re.S)
    assert block, "复制到个人技能失败原因 → 文案键的映射表丢了"
    return dict(re.findall(r'"([a-z_]+)":\s*"([^"]+)"', block.group(1)))


def _toast(lang: str) -> dict:
    data = json.loads((LOCALES / lang / "skills.json").read_text(encoding="utf-8"))
    return data["toast"]


def test_every_engine_reason_has_a_locale_key():
    keys = _fail_key_map()
    missing = sorted(_engine_reasons() - set(keys))
    assert not missing, f"这些 reason 没登记文案键，界面会回落成通用文案: {missing}"


def test_each_fail_key_exists_in_zh_and_en():
    keys = _fail_key_map()
    zh, en = _toast("zh"), _toast("en")
    for _reason, key in keys.items():
        short = key.split("skills.toast.")[-1]
        assert short in zh, f"zh 语言包缺 {short}"
        assert short in en, f"en 语言包缺 {short}"


def test_unknown_reason_falls_back_to_a_key_that_exists():
    src = SKILLS_ROUTE.read_text(encoding="utf-8")
    assert '"skills.toast.copy_to_user_failed_unknown"' in src
    assert "copy_to_user_failed_unknown" in _toast("zh")
    assert "copy_to_user_failed_unknown" in _toast("en")


def test_failure_detail_carries_no_raw_reason_token():
    src = SKILLS_ROUTE.read_text(encoding="utf-8")
    # message_params 必须是空字典：把 reason 拼进 {{msg}} 就等于把内部 token 上屏
    assert '"message_params": {}' in src
    assert '"message_params": {"msg": reason}' not in src


def test_frontend_reads_message_key_from_detail():
    src = VIEW.read_text(encoding="utf-8")
    assert "(e && (e.detail || {}))" in src, "catch 分支没有从 e.detail 取后端结构化字段"
    assert "_det.message_key" in src
    assert "G.I18N.t(e.message_key" not in src, "仍在读恒不命中的 e.message_key（死代码）"
