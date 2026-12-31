import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
APP = REPO / "src" / "api" / "frontend" / "app" / "src"
SHELL = REPO / "src" / "api" / "frontend" / "shell"
VIEW = APP / "views" / "EventView.vue"

EXPECTED_LABEL = {"zh": "一键反馈", "en": "One-click feedback"}


def _view_text() -> str:
    return VIEW.read_text(encoding="utf-8")


def _fallback_default(text: str, key: str) -> str:
    m = re.search(rf"^\s*{re.escape(key)}:\s*'([^']*)',", text, re.M)
    assert m, f"EventView.vue 缺少 {key} 的回退默认值（t() 命中不到 locale 时会渲染裸 key）"
    return m.group(1)


def test_fail_actions_expose_only_feedback():
    text = _view_text()
    assert 'data-ev-act="failfeedback"' in text, "失败原因区缺少一键反馈入口"
    assert "failretry" not in text, (
        "EventView.vue 仍残留 failretry（失败区的第二个重派入口或它的 dead 分支）："
        "该动作与状态行 redispatch 同源，属重复入口，应删除按钮与 handler 分支"
    )
    assert "btn_fail_retry" not in text, (
        "按钮已删，btn_fail_retry 词条仍留在组件默认值里——留着会让人以为还有第二个入口"
    )


def test_status_row_redispatch_entry_kept():
    text = _view_text()
    assert 'data-ev-act="redispatch"' in text, (
        "EventView.vue 丢失状态行的重新派发入口——重派能力只剩这条路径，"
        "删掉会让卡死/已取消的事件没有任何前端恢复手段"
    )
    assert re.search(r"act === 'redispatch'", text), "redispatch 按钮缺少 handler 分支"


def test_contact_human_label_consistent_across_sources():
    fallback = _fallback_default(_view_text(), "btn_contact_human")
    zh = json.loads((SHELL / "locales" / "zh" / "events.json").read_text(encoding="utf-8"))
    en = json.loads((SHELL / "locales" / "en" / "events.json").read_text(encoding="utf-8"))
    assert fallback == EXPECTED_LABEL["zh"], (
        f"组件回退默认值={fallback!r}，应为 {EXPECTED_LABEL['zh']!r}"
    )
    assert zh.get("btn_contact_human") == EXPECTED_LABEL["zh"], (
        f"zh/events.json btn_contact_human={zh.get('btn_contact_human')!r}，"
        f"应为 {EXPECTED_LABEL['zh']!r}"
    )
    assert en.get("btn_contact_human") == EXPECTED_LABEL["en"], (
        f"en/events.json btn_contact_human={en.get('btn_contact_human')!r}，"
        f"应为 {EXPECTED_LABEL['en']!r}"
    )
    for lang, pack in (("zh", zh), ("en", en)):
        assert "btn_fail_retry" not in pack, (
            f"{lang}/events.json 仍留 btn_fail_retry 词条——该按钮已删，词条是死键"
        )


def test_feedback_open_failed_fallback_consistent_across_sources():
    fallback = _fallback_default(_view_text(), "feedback_open_failed")
    zh = json.loads((SHELL / "locales" / "zh" / "events.json").read_text(encoding="utf-8"))
    en = json.loads((SHELL / "locales" / "en" / "events.json").read_text(encoding="utf-8"))
    assert zh.get("feedback_open_failed"), "zh/events.json 缺 feedback_open_failed 词条"
    assert en.get("feedback_open_failed"), "en/events.json 缺 feedback_open_failed 词条"
    assert fallback == zh["feedback_open_failed"], (
        f"组件回退默认值={fallback!r}，应与 zh 词条 {zh['feedback_open_failed']!r} 一致"
    )