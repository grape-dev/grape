from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VUE = ROOT / "src/api/frontend/app/src/views/RuntimesView.vue"
ADMIN_VUE = ROOT / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"
ADMIN_PROVIDER_FORM = (ROOT / "src/api/frontend/app/src/views/components"
                       / "AdminGlobalWorkers" / "ProviderForm.vue")
DEVBOX_BADGE = ROOT / "src/api/frontend/app/src/views/components/DevboxValidationBadge.vue"
DEVBOX_COMPOSABLE = ROOT / "src/api/frontend/app/src/composables/useDevboxCredentials.js"
BACKEND = ROOT / "src/domains/mgmt/routes/devbox.py"
LOCALE_ZH = ROOT / "src/api/frontend/shell/locales/zh/runtimes.json"
LOCALE_EN = ROOT / "src/api/frontend/shell/locales/en/runtimes.json"


def _devbox_card_block() -> str:
    vue = VUE.read_text(encoding="utf-8")
    start = vue.index("选项四：DevBox 沙箱")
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
    inputs = re.findall(r"<input[^>]*>", block)
    assert len(inputs) <= 2, f"DevBox 卡出现了额外的输入项（疑似手工凭据入口）: {inputs}"
    assert not any('type="password"' in i for i in inputs), \
        "DevBox 卡不应出现密钥输入框（AK/SK 在 General Settings）"


def test_devbox_card_uses_aksk_exchange_and_revalidate():
    block = _devbox_card_block()
    comp = DEVBOX_COMPOSABLE.read_text(encoding="utf-8")
    assert "doDevboxAutoCreate" in block
    assert "/devbox/credentials" in comp
    assert "doDevboxRevalidate" in block and "/devbox/credentials/revalidate" in comp
    assert "devbox.validation_" in block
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
    admin = ADMIN_PROVIDER_FORM.read_text(encoding="utf-8")
    assert 'v-model.trim="pform.api_key"' in admin


def test_invalid_badge_and_regenerate_entry_present():
    block = _devbox_card_block()
    comp = DEVBOX_COMPOSABLE.read_text(encoding="utf-8")
    badge = DEVBOX_BADGE.read_text(encoding="utf-8")
    assert "rtv-dbx-badge" in badge, "缺少校验徽标"
    assert "data-validation-status" in badge and "data-effective-state" in badge, \
        "校验徽标必须把 status/effective_state 暴露为 data 属性"
    assert "dbxValidationState(dbxExisting)" in block
    assert "dbxExisting.validation_status" in block
    assert "dbxExisting.validation_error" in block
    assert "dbxExisting.validation_effective_state" in block
    assert "doDevboxRevalidate()" in block
    assert "dbxValidationState(dbxExisting) === 'invalid'" in block
    assert "doDevboxRegenerateAfterRevoke()" in block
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
