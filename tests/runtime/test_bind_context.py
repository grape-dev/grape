from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
APP = ROOT / "src/api/frontend/shell/js/app.js"
ACCT = ROOT / "src/api/frontend/app/src/views/AccountView.vue"
ONB = ROOT / "src/api/frontend/app/src/views/OnboardingView.vue"
BIND = ROOT / "src/api/frontend/app/src/components/BindDialog.vue"
PAT = ROOT / "src/api/frontend/app/src/components/PatDialog.vue"


def _bind() -> str:
    return BIND.read_text(encoding="utf-8")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_bind_dialog_splits_by_allowpat():
    src = _bind()
    assert "allowPat" in src, "缺 allowPat 上下文开关"
    assert "oauthConfigured && allowPat" in src, "引导页缺双页签渲染条件"
    assert "manual_token" in src, "缺 PAT 页签字样"
    assert "!oauthConfigured && !allowPat" in src, "缺安全页「未开通 OAuth」分支"
    assert "bind_unavailable_hint" in src and "go_credentials_btn" in src, "缺指路凭据管理文案"
    assert "app.nav('account', 'credentials')" in src, "指路入口未走 nav（壳内无 hashchange）"


def test_bind_dialog_keeps_both_paths_decoupled():
    src = _bind()
    assert "/auth/bind/" in src, "OAuth 授权未走 /auth/bind"
    assert "/settings/credentials" in src, "PAT 保存未走 /settings/credentials"
    assert "platform_tokens" in src, "PAT 载荷不对"
    assert "startOauth" in src and "savePat" in src, "OAuth/PAT 未分成两条独立路径"


def test_security_tab_uses_oauth_only_context():
    src = _read(ACCT)
    assert "<BindDialog" in src, "账号安全页未用共享绑定组件"
    i = src.index("<BindDialog")
    seg = src[i:i + 600]
    assert ':allow-pat="false"' in seg, "账号安全页必须传 allowPat=false（纯 OAuth）"
    for marker in ("manualTokenInput", "bindTabToken", "manualBindForm"):
        assert marker not in src, f"账号安全页仍残留 PAT 表单: {marker}"


def test_security_rows_hide_actions_for_unconfigured_channel():
    src = _read(ACCT)
    i = src.find('v-if="!channelConfigured(p.provider)"')
    assert i >= 0, "第三方账号行缺「未开通 OAuth」分支"
    seg = src[i:src.find("<!-- token 过期 -->", i)]
    assert "openBind(" not in seg, "未开通渠道不应渲染绑定入口"
    assert "unbindProvider(" not in seg, "未开通渠道不应渲染解绑入口"
    assert "bind_unavailable_badge" in seg and "bind_unavailable_hint" in seg, "缺灰态说明"


def test_guide_page_uses_pat_enabled_context():
    src = _read(ONB)
    assert "<BindDialog" in src, "引导页未用共享绑定组件"
    i = src.index("<BindDialog")
    seg = src[i:i + 600]
    assert ':allow-pat="true"' in seg, "引导页必须传 allowPat=true（OAuth + PAT 双模式）"
    assert 'chrome="shell"' in seg, "引导页弹层应沿用壳弹层外观（样式与之前一致）"


def test_shell_keeps_only_compat_entry():
    src = _read(APP)
    assert "_bindManualForm" not in src, "壳里仍残留 PAT 表单字符串拼 DOM"
    assert "_bindDoManual" not in src, "壳里仍残留手动令牌提交路径"
    assert "__grapeOnboardingOpenBind" in src, "壳侧缺组件兼容入口"


def test_pat_save_refreshes_relation_snapshot():
    app = _read(APP)
    assert "function refreshRepoLinks(" in app, "shell 缺关系刷新函数"
    assert "refreshRepoLinks," in app, "refreshRepoLinks 未导出到 app.*"
    assert "/auth/platform-links" in app, "关系刷新未走 /auth/platform-links"
    bind = _bind()
    assert "refreshRelations" in bind, "绑定弹层保存后未刷新关系"
    onb = _read(ONB)
    assert "refreshRepoLinks" in onb, "引导页绑定成功后未刷新关系"
    acct = _read(ACCT)
    assert "refreshRepoLinks" in acct, "凭据页保存 PAT 后未刷新关系"


def test_pat_dialog_is_pat_only():
    src = _read(PAT)
    assert "/settings/credentials" in src, "PAT 弹窗未走凭据接口"
    assert "/auth/bind/" not in src, "PAT 弹窗混入 OAuth 绑定调用"
    assert "oauthBindBtn" not in src, "PAT 弹窗混入 OAuth 按钮"
