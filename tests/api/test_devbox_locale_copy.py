"""DevBox 前端文案守卫（12-04 用户裁定 + 13002 链路锁步）。

钉死三件事：
  1. `runtimes.json`（zh/en）`devbox.*` 的全部 value 不得含「华为/Huawei」——
     用户裁定 DevBox 卡片文案只写 DevBox（12-04，同 RuntimesView 卡标题/
     DBX_CONSOLE_LABEL/devbox.py 13002 文案，commit 5dd3a9f90a）。
  2. LLM 凭据来源提示 key（llm_from/llm_src_user/llm_not_ready/go_config/
     llm_route_hint）zh/en 两份都必须存在且为字符串——RuntimesView t() 直读
     `runtimes.devbox.*`，缺 key 英文界面回落到 key 本身（I18N.t 精确点路径，
     不跨前缀回落，同 test_skills_view_locale_keys 教训）。
  3. 前端 DBX_CONSOLE_LABEL 字面量必须原样出现在后端 13002 错误 message 里——
     前端按该字串 split 渲染超链接（commit 1787af 机制），两边措辞漂移即断链：
     超链接退化成纯文本。源码文本断言（同仓 getsource 型守卫惯例）。
"""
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
    """裁定：devbox 命名空间的用户可见文案不出现「华为/Huawei」字眼。"""
    for lang in ("zh", "en"):
        for key, val in _devbox_block(lang).items():
            assert not re.search(r"华为|Huawei", str(val)), \
                f"{lang} runtimes.json devbox.{key} 含华为字眼: {val!r}"


def test_llm_hint_keys_exist_both_locales():
    """LLM 凭据来源提示 key：zh/en 都在、都是字符串（t() 直渲染）。"""
    for lang in ("zh", "en"):
        block = _devbox_block(lang)
        for key in LLM_HINT_KEYS:
            assert isinstance(block.get(key), str) and block[key], \
                f"{lang} runtimes.json devbox.{key} 缺失或非字符串"


def test_llm_missing_short_retired():
    """devbox 卡只留一处未配置提示（llm_from 行）；llm_missing_short 文案
    与词条一并退役，防折叠态/表单内两处警示回潮。"""
    vue = VUE.read_text(encoding="utf-8")
    assert "llm_missing_short" not in vue, \
        "RuntimesView 又用了 devbox.llm_missing_short（裁定只留 llm_from 一处提示）"
    for lang in ("zh", "en"):
        assert "llm_missing_short" not in _devbox_block(lang), \
            f"{lang} runtimes.json devbox.llm_missing_short 词条应随 UI 退役删除"


def test_console_label_lockstep_with_backend_13002_message():
    """前端 split 锚点（devbox.console_label 词条）与后端 13002 message 锁步。

    D1 key 化（架构守护 2026-12-08 第 10 轮）：锚点从 Vue 常量字面量改为
    locale 词条 devbox.console_label 的 zh 值——zh 用户的 13002 message 内嵌
    该文案，split(VIEW_LABEL) 才切得开。锁步判据：zh 词条值必须原样出现在
    后端 message 里；en 侧链路同一 t() 键自然对齐。
    """
    vue = VUE.read_text(encoding="utf-8")
    m = re.search(r"const DBX_CONSOLE_LABEL = t\('devbox\.console_label'\)", vue)
    assert m, "RuntimesView.vue 缺 DBX_CONSOLE_LABEL 的 devbox.console_label 键引用"
    zh_block = _devbox_block("zh")
    label = zh_block.get("console_label")
    assert isinstance(label, str) and label, "zh runtimes.json devbox.console_label 缺失"
    en_label = _devbox_block("en").get("console_label")
    assert isinstance(en_label, str) and en_label, "en runtimes.json devbox.console_label 缺失"
    backend = BACKEND.read_text(encoding="utf-8")
    # message 为多段字面量拼接，label 前允许空白（「请前往 DevBox API Key 控制台」）：
    # 前端 includes/split 只锚 label 本身，只要 label 原样在 message 中链路即不断
    assert label in backend and "请前往" in backend, \
        f"后端 13002 message 不含 label「{label}」，前端超链接渲染将断链"
