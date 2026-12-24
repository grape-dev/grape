import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"
VUE = REPO / "src" / "api" / "frontend" / "app" / "src" / "views" / "RuntimesView.vue"
BACKEND = REPO / "src" / "domains" / "mgmt" / "routes" / "devbox.py"

LLM_HINT_KEYS = ("llm_from", "llm_src_user", "llm_not_ready",
                 "go_config", "llm_route_hint")


def _devbox_block(lang):
    d = json.loads((LOCALES / lang / "runtimes.json").read_text(encoding="utf-8"))
    assert isinstance(d.get("devbox"), dict), f"{lang} runtimes.json 缺 devbox 块"
    return d["devbox"]


def test_devbox_copy_has_no_huawei_wording():
    for lang in ("zh", "en"):
        for key, val in _devbox_block(lang).items():
            assert not re.search(r"华为|Huawei", str(val)), \
                f"{lang} runtimes.json devbox.{key} 含华为字眼: {val!r}"


def test_llm_hint_keys_exist_both_locales():
    for lang in ("zh", "en"):
        block = _devbox_block(lang)
        for key in LLM_HINT_KEYS:
            assert isinstance(block.get(key), str) and block[key], \
                f"{lang} runtimes.json devbox.{key} 缺失或非字符串"


def test_llm_missing_short_retired():
    vue = VUE.read_text(encoding="utf-8")
    assert "llm_missing_short" not in vue, \
        "RuntimesView 又用了 devbox.llm_missing_short（裁定只留 llm_from 一处提示）"
    for lang in ("zh", "en"):
        assert "llm_missing_short" not in _devbox_block(lang), \
            f"{lang} runtimes.json devbox.llm_missing_short 词条应随 UI 退役删除"


def test_console_label_lockstep_with_backend_13002_message():
    vue = VUE.read_text(encoding="utf-8")
    m = re.search(r"const DBX_CONSOLE_LABEL = t\('devbox\.console_label'\)", vue)
    assert m, "RuntimesView.vue 缺 DBX_CONSOLE_LABEL 的 devbox.console_label 键引用"
    zh_block = _devbox_block("zh")
    label = zh_block.get("console_label")
    assert isinstance(label, str) and label, "zh runtimes.json devbox.console_label 缺失"
    en_label = _devbox_block("en").get("console_label")
    assert isinstance(en_label, str) and en_label, "en runtimes.json devbox.console_label 缺失"
    backend = BACKEND.read_text(encoding="utf-8")
    assert label in backend and "请前往" in backend, \
        f"后端 13002 message 不含 label「{label}」，前端超链接渲染将断链"
