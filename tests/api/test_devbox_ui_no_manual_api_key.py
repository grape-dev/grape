"""DevBox 第四卡「配置入口/来源」静态守卫（§10.22.0，2026-12-22）。

用户侧 personal/repo **没有手工填写 API key 的入口**：唯一输入是 General Settings
的 AK/SK，凭据由 relay 换发并落库复用。本测试锁死 UI/文案，防止演进时又长回
「请配置 API key」形态：
1. 选项四（DevBox 卡）模板里不得出现 API Key 输入框/表单绑定/apiKey 提交字段；
2. DevBox 卡不得走通用 `/settings/runtime-credentials` 手工 platform_api_key 通道；
3. 用户可见的缺失文案必须指向 General Settings（AK/SK）或管理员，禁止「请配置 API key」；
4. 已有凭据的可用性展示/重新校验入口存在（valid/invalid/pending 三态）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VUE = ROOT / "src/api/frontend/app/src/views/RuntimesView.vue"
ADMIN_VUE = ROOT / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"
# 2026-12-24 组件拆分：admin 侧 Provider 表单（含 API key 输入）在 ProviderForm.vue。
ADMIN_PROVIDER_FORM = (ROOT / "src/api/frontend/app/src/views/components"
                       / "AdminGlobalWorkers" / "ProviderForm.vue")
# 2026-12-23 UI 拆分：校验徽标/文案样式在组件，状态归一与换发动作在 composable。
DEVBOX_BADGE = ROOT / "src/api/frontend/app/src/views/components/DevboxValidationBadge.vue"
DEVBOX_COMPOSABLE = ROOT / "src/api/frontend/app/src/composables/useDevboxCredentials.js"
BACKEND = ROOT / "src/domains/mgmt/routes/devbox.py"
LOCALE_ZH = ROOT / "src/api/frontend/shell/locales/zh/runtimes.json"
LOCALE_EN = ROOT / "src/api/frontend/shell/locales/en/runtimes.json"


def _devbox_card_block() -> str:
    """选项四 DevBox 卡模板（从注释锚到下一个同级 section 结束）。"""
    vue = VUE.read_text(encoding="utf-8")
    start = vue.index("选项四：DevBox 沙箱")
    # DevBox 是第四个（最后一个）卡片：片段到模板收尾（</template> + script setup）为止
    tail = vue.index("</template>\n\n<script setup>", start)
    return vue[start:tail]


def _devbox_locale(lang: str) -> dict:
    path = LOCALE_ZH if lang == "zh" else LOCALE_EN
    return json.loads(path.read_text(encoding="utf-8"))["devbox"]


def test_devbox_card_has_no_manual_api_key_input():
    block = _devbox_card_block()
    assert "v-model=\"sbCredForm.apiKey\"" not in block
    assert "platform_api_key" not in block
    assert "runtime-credentials" not in block, \
        "DevBox 卡不得退回复用通用手工凭据表单（无手工 API key 入口）"
    # 输入控件层面：DevBox 卡只有名称/并发数两个文本输入
    inputs = re.findall(r"<input[^>]*>", block)
    assert len(inputs) <= 2, f"DevBox 卡出现了额外的输入项（疑似手工凭据入口）: {inputs}"
    assert not any('type="password"' in i for i in inputs), \
        "DevBox 卡不应出现密钥输入框（AK/SK 在 General Settings）"


def test_devbox_card_uses_aksk_exchange_and_revalidate():
    block = _devbox_card_block()
    # 模板仍绑定 dbx* 动作；/devbox/credentials* 调用已下沉 composable。
    comp = DEVBOX_COMPOSABLE.read_text(encoding="utf-8")
    assert "doDevboxAutoCreate" in block
    assert "/devbox/credentials" in comp
    assert "doDevboxRevalidate" in block and "/devbox/credentials/revalidate" in comp
    assert "devbox.validation_" in block
    # AK/SK 来源提示：用户可见文案必须指向 General Settings（不在模板里直写）
    assert "General Settings" in _devbox_locale("zh")["form_desc"]
    assert "General Settings" in _devbox_locale("en")["form_desc"]


def test_user_facing_errors_never_ask_to_configure_api_key():
    backend = BACKEND.read_text(encoding="utf-8")
    zh, en = _devbox_locale("zh"), _devbox_locale("en")
    for text in list(zh.values()) + list(en.values()):
        if not isinstance(text, str):
            continue
        assert "配置 API key" not in text and "配置 API Key" not in text, text
        assert "configure API key" not in text.lower(), text
    # aksk_missing 指向 General Settings；relay_unavailable 指向管理员
    assert "General Settings" in backend
    assert "联系管理员" in backend
    assert "请配置 API key" not in backend
    assert "请配置 API Key" not in backend


def test_existing_credential_exposes_validation_state_and_revalidate():
    zh = _devbox_locale("zh")
    en = _devbox_locale("en")
    for key in ("validation_pending", "validation_validating", "validation_valid",
                "validation_invalid", "revalidate"):
        assert key in zh and key in en, f"缺 devbox.{key}（zh/en 都要）"
    # admin 侧 Provider 表单仍保留 API key（global=Admin Provider，合法）
    admin = ADMIN_PROVIDER_FORM.read_text(encoding="utf-8")
    assert 'v-model.trim="pform.api_key"' in admin


def test_invalid_badge_and_regenerate_entry_present():
    """P1-5：DevBox 用户卡必须展示 status/error/effective_state；invalid 有失败
    徽标与「重新校验 / 重新生成（先吊销）」入口；unknown 不得显示成可用。

    2026-12-23 拆分后锚点：徽标在 components/DevboxValidationBadge.vue，状态归一
    与换发动作在 composables/useDevboxCredentials.js；模板绑定名保持 dbx*。
    """
    block = _devbox_card_block()
    comp = DEVBOX_COMPOSABLE.read_text(encoding="utf-8")
    badge = DEVBOX_BADGE.read_text(encoding="utf-8")
    # 三字段都要进模板：status 徽标、error 文本、effective_state（data/title）。
    assert "rtv-dbx-badge" in badge, "缺少校验徽标"
    assert "data-validation-status" in badge and "data-effective-state" in badge, \
        "校验徽标必须把 status/effective_state 暴露为 data 属性"
    assert "dbxValidationState(dbxExisting)" in block
    assert "dbxExisting.validation_status" in block
    assert "dbxExisting.validation_error" in block
    assert "dbxExisting.validation_effective_state" in block
    # invalid 才出现的「重新生成（先吊销）」入口 + 既有重新校验。
    assert "doDevboxRevalidate()" in block
    assert "dbxValidationState(dbxExisting) === 'invalid'" in block
    assert "doDevboxRegenerateAfterRevoke()" in block
    # 归一函数：blocked_* 优先；默认 unknown，只有显式 valid 才可用。
    state_seg = comp.split("function dbxValidationState", 1)[1].split(
        "function dbxValidationLabel", 1)[0]
    assert "blocked_invalid_credential" in state_seg
    assert "blocked_pending_validation" in state_seg
    assert "return 'unknown'" in state_seg
    label_seg = comp.split("function dbxValidationLabel", 1)[1].split(
        "function doDevboxRevalidate", 1)[0]
    assert "t('devbox.validation_pending')" in label_seg, \
        "unknown/pending 必须回落「待探测」，不能显示可用"
    regen = comp.split("function doDevboxRegenerateAfterRevoke", 1)[1].split(
        "onUnmounted", 1)[0]
    assert "revoke(cid)" in regen, \
        "重新生成必须先走吊销（每用户限一枚，服务端 409 闸）"