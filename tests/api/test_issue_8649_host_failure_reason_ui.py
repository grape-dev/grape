import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "src" / "api" / "frontend" / "app" / "src" / "lib" / "hostFailure.js"
LOCALES = ROOT / "src" / "api" / "frontend" / "shell" / "locales"


_NODE_PROBE = r"""
import { pathToFileURL } from 'node:url'
import fs from 'node:fs'
const modulePath = process.env.HOST_FAILURE_MODULE
const localesDir = process.env.HOST_FAILURE_LOCALES
const mod = await import(pathToFileURL(modulePath).href)
const zh = JSON.parse(fs.readFileSync(localesDir + '/zh/repos.json', 'utf8'))
const en = JSON.parse(fs.readFileSync(localesDir + '/en/repos.json', 'utf8'))
function makeT(locale) {
  return (key, vars = {}) => {
    let cur = locale
    for (const part of key.replace(/^repos\./, '').split('.')) cur = cur && cur[part]
    if (typeof cur !== 'string') return ''
    return cur.replace(/\{\{(\w+)\}\}/g, (_m, k) => String(vars[k] || ''))
  }
}
const label = (p) => (p === 'github' ? 'GitHub' : p)
const tzh = makeT(zh)
const ten = makeT(en)
const det = { reason: 'invite_member_conflict', provider: 'github', bot_username: 'grape-bot' }
const key = mod.hostFailureReasonKey(det)
const out = {
  keys: {
    known: key,
    unknown: mod.hostFailureReasonKey({ reason: 'totally_unknown' }),
    empty: mod.hostFailureReasonKey({}),
    probe: mod.hostFailureReasonKey({ reason: 'permission_probe_failed:429' }),
  },
  zh_conflict: mod.hostFailureToast(det, key, { t: tzh, platformLabel: label }),
  en_conflict: mod.hostFailureToast(det, key, { t: ten, platformLabel: label }),
  zh_rate: mod.hostFailureToast(
    { reason: 'invite_rate_limited', provider: 'github' },
    mod.hostFailureReasonKey({ reason: 'invite_rate_limited' }), { t: tzh, platformLabel: label }),
  en_perm: mod.hostFailureToast(
    { reason: 'invite_permission_denied', provider: 'github', bot_username: 'grape-bot' },
    mod.hostFailureReasonKey({ reason: 'invite_permission_denied' }), { t: ten, platformLabel: label }),
  zh_missing: mod.hostFailureToast(
    { reason: 'missing_credentials', provider: 'github' },
    mod.hostFailureReasonKey({ reason: 'missing_credentials' }), { t: tzh, platformLabel: label }),
  en_host_token: mod.hostFailureToast(
    { reason: 'host_token_missing', provider: 'github' },
    mod.hostFailureReasonKey({ reason: 'host_token_missing' }), { t: ten, platformLabel: label }),
  retryable: mod.hostFailureToast(
    { reason: 'unknown_x', retryable: true, provider: 'github' },
    mod.hostFailureReasonKey({ reason: 'unknown_x' }), { t: tzh }),
  non_retryable: mod.hostFailureToast(
    { reason: 'unknown_x', retryable: false, provider: 'github' },
    mod.hostFailureReasonKey({ reason: 'unknown_x' }), { t: tzh }),
  zh_suggested_action: mod.hostFailureToast(
    { reason: 'invite_invalid', provider: 'github',
      suggested_action: '后端操作指引：将机器人授予 Admin 权限' },
    mod.hostFailureReasonKey({ reason: 'invite_invalid' }), { t: tzh, platformLabel: label }),
  en_suggested_action: mod.hostFailureToast(
    { reason: 'invite_invalid', provider: 'github',
      suggested_action: 'backend actionable guidance' },
    mod.hostFailureReasonKey({ reason: 'invite_invalid' }), { t: ten, platformLabel: label }),
  en_legacy_zh_action: mod.hostFailureToast(
    { reason: 'invite_invalid', provider: 'github',
      suggested_action: '后端操作指引：将机器人授予 Admin 权限' },
    mod.hostFailureReasonKey({ reason: 'invite_invalid' }), { t: ten, platformLabel: label }),
  en_action_key: mod.hostFailureToast(
    { reason: 'unknown_x', provider: 'github',
      suggested_action: 'repos.host.reason.invite_invalid' },
    mod.hostFailureReasonKey({ reason: 'unknown_x' }), { t: ten, platformLabel: label }),
  zh_owner_type: mod.hostFailureToast(
    { reason: 'owner_type_unavailable', provider: 'github', retryable: true },
    mod.hostFailureReasonKey({ reason: 'owner_type_unavailable' }), { t: tzh, platformLabel: label }),
  en_owner_type: mod.hostFailureToast(
    { reason: 'owner_type_unavailable', provider: 'github', retryable: true },
    mod.hostFailureReasonKey({ reason: 'owner_type_unavailable' }), { t: ten, platformLabel: label }),
}
console.log(JSON.stringify(out))
"""


def _probe():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    env = {"HOST_FAILURE_MODULE": str(MODULE),
           "HOST_FAILURE_LOCALES": str(LOCALES)}
    r = subprocess.run(
        [node, "--input-type=module", "-e", _NODE_PROBE],
        capture_output=True, text=True, timeout=30,
        env={**__import__("os").environ, **env},
    )
    assert r.returncode == 0, f"node probe failed: {r.stderr[:1000]}"
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def probe():
    return _probe()


def test_repos_view_consumes_structured_host_failure_reasons():
    src = (ROOT / "src" / "api" / "frontend" / "app" / "src" / "views" / "ReposView.vue").read_text(encoding="utf-8")
    assert "hostFailureReasonKey" in src
    assert "hostFailureToast" in src
    assert "../lib/hostFailure.js" in src


def test_host_failure_reason_mapping_and_toast_behavior(probe):
    keys = probe["keys"]
    assert keys["known"] == "repos.host.reason.invite_member_conflict"
    assert keys["unknown"] == "repos.host.reason.totally_unknown"
    assert keys["empty"] == ""
    assert keys["probe"] == "repos.host.reason.permission_probe_failed"

    assert "维护者" in probe["zh_conflict"]
    assert "Maintainer" in probe["en_conflict"]
    assert "Write/Push" in probe["zh_conflict"]
    assert "Maintainer/Admin" in probe["zh_conflict"]
    assert "GitHub" in probe["zh_rate"]
    assert "grape-bot" in probe["en_perm"]
    assert "平台全局机器人" in probe["zh_missing"]
    assert "owner" in probe["en_host_token"].lower() or "account" in probe["en_host_token"].lower()
    assert probe["retryable"] == "托管服务暂时异常，请稍后重试；若已创建 webhook，可使用「修复托管」"
    assert probe["non_retryable"] == "托管失败，请检查仓库管理员权限与平台机器人配置后重试"
    assert "机器人邀请未通过平台校验" in probe["zh_suggested_action"]
    assert "后端操作指引" not in probe["zh_suggested_action"]
    assert "backend actionable guidance" not in probe["en_suggested_action"]
    assert not re.search(r"[\u4e00-\u9fff]", probe["en_suggested_action"])
    assert not re.search(r"[\u4e00-\u9fff]", probe["en_legacy_zh_action"])
    assert "Write/Push" in probe["en_legacy_zh_action"]
    assert probe["en_legacy_zh_action"] == probe["en_suggested_action"]
    assert probe["en_action_key"] == probe["en_suggested_action"]
    assert "归属类型" in probe["zh_owner_type"]
    assert "personal or an organization" in probe["en_owner_type"]


def test_host_failure_reason_contract_matches_backend_and_locales():
    from src.domains.mgmt.routes import repos as routes

    backend_reasons = set(routes._BOT_FAILURE_REASONS)
    expected_locale_keys = backend_reasons | {
        "bot_default", "default", "default_retryable"}
    for reason in backend_reasons:
        action_key = routes._suggested_action_for_bot_reason(reason)
        assert action_key == f"repos.host.reason.{reason}"
        assert action_key.isascii() and action_key.startswith("repos.host.reason.")
    assert (routes._suggested_action_for_bot_reason("permission_probe_failed:429")
            == "repos.host.reason.permission_probe_failed")
    seen = {}
    for lang in ("zh", "en"):
        data = json.loads((LOCALES / lang / "repos.json").read_text(encoding="utf-8"))
        reason_map = data.get("host", {}).get("reason", {})
        seen[lang] = set(reason_map)
        assert seen[lang] == expected_locale_keys, f"{lang} repos.host.reason 键与契约不一致"
    assert seen["zh"] == seen["en"]