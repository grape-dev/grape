"""Issue #7037 复审第7轮：错误码 → 词条覆盖门禁（从后端 raise 站点派生，不手抄清单）。

背景：同一张「一键修复」按钮会调 `webhook/rebuild`，失败后再调 `rehost`；两条腿抛的
错误码分别来自 `repos.py` 的几个处理函数和凭据守卫。此前前端 `_ERR_KEYS` 与 JS 断言
都靠手写清单，漏登一个码时用例照样绿（真实发生过：`rehost` 的三个凭据码整轮漏登，
英文界面回退后端中文原文）。

因此这里不看源码形态，而是**从后端代码里把可达码抽出来**，再要求每个码在前端有词条：
    - 前端映射表 `_ERR_KEYS`（SettingsView.vue）指向的 `settings.host.err_*`，
    - 或全局 `error.<code>` 表（shell/locales/*/app.json）。
新增码不登记 → 本用例红，而不是等人工在英文界面看见中文。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOS = ROOT / "src/domains/mgmt/routes/repos.py"
GUARD = ROOT / "src/domains/mgmt/user/repo_credential_guard.py"
SETTINGS_VUE = ROOT / "src/api/frontend/app/src/views/SettingsView.vue"
SHELL = ROOT / "src/api/frontend/shell/locales"

# 「一键修复/仓库接入」这条链上的后端函数。只覆盖可达的函数，避免把整仓几百个码
# 都拖进门禁；新增同类动作时把函数名加进来。
REPAIR_HANDLERS = (
    "bind_repo_host_user",
    "request_repo_host",
    "_resolve_repo_action_key",
    "_webhook_action_error",
    "_run_webhook_action",
    "rebuild_repo_webhook_action",
    "generate_repo_webhook_secret_action",
    "rehost_repo_with_current_user",
)

_CODE_RE = re.compile(r'"error_code":\s*"([A-Z][A-Z0-9_]+)"|error_code="([A-Z][A-Z0-9_]+)"')


def _func_span(src: str, name: str) -> str:
    start = src.find(f"\ndef {name}(")
    assert start > 0, f"找不到函数 {name}（门禁清单过期？）"
    nxt = src.find("\ndef ", start + 1)
    deco = src.find("\n@router", start + 1)
    end = min(x for x in (nxt if nxt > 0 else len(src), deco if deco > 0 else len(src)))
    return src[start:end]


def _codes_in(text: str) -> set[str]:
    return {a or b for a, b in _CODE_RE.findall(text)}


def _frontend_map() -> dict[str, str]:
    src = SETTINGS_VUE.read_text()
    start = src.index("const _ERR_KEYS = {")
    end = src.index("}", start)
    block = src[start:end]
    return dict(re.findall(r"([A-Z][A-Z0-9_]+):\s*'([^']+)'", block))


def _locales(name: str) -> tuple[dict, dict]:
    zh = json.loads((SHELL / "zh" / name).read_text())
    en = json.loads((SHELL / "en" / name).read_text())
    return zh, en


def test_repair_path_codes_all_have_bilingual_entries():
    repos_src = REPOS.read_text()
    codes: set[str] = set()
    for fn in REPAIR_HANDLERS:
        codes |= _codes_in(_func_span(repos_src, fn))
    codes |= _codes_in(GUARD.read_text())
    assert codes, "派生到空集合，抽取逻辑失效（不能静默通过）"

    emap = _frontend_map()
    zh_settings, en_settings = _locales("settings.json")
    zh_app, en_app = _locales("app.json")

    missing: list[str] = []
    for code in sorted(codes):
        key = emap.get(code)
        if key:
            short = key.split(".")[-1]
            zh_hit, en_hit = zh_settings["host"].get(short), en_settings["host"].get(short)
            if not zh_hit or not en_hit:
                missing.append(f"{code} → {key} 词条缺中/英（zh={bool(zh_hit)} en={bool(en_hit)}）")
            continue
        if code in zh_app.get("error", {}) and code in en_app.get("error", {}):
            continue
        missing.append(f"{code}: 既不在 _ERR_KEYS，也不在全局 error.<code> 表")
    assert not missing, "「一键修复」可达错误码缺本地化：\n" + "\n".join(missing)


def test_rehost_credential_codes_are_registered():
    """本轮真实漏登的三个码单独钉住（防止抽取逻辑调整后悄悄放过）。"""
    codes = ("CREDENTIAL_TOKEN_REJECTED_UPSTREAM", "CREDENTIAL_PERMISSION_DENIED",
             "CREDENTIAL_VERIFY_FAILED")
    emap = _frontend_map()
    zh_settings, en_settings = _locales("settings.json")
    for code in codes:
        key = emap.get(code)
        assert key, f"{code} 未进 _ERR_KEYS"
        short = key.split(".")[-1]
        assert zh_settings["host"].get(short), f"{code} zh 词条缺"
        assert en_settings["host"].get(short), f"{code} en 词条缺"