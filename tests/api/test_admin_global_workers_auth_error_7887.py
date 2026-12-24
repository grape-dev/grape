"""Issue #7887 前端：401/403 显式 authError + 重新登录提示，scan 软入队兼容。"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "src/api/frontend/app/src"


def _read(rel):
    return (APP / rel).read_text(encoding="utf-8")


def test_state_refresh_401_403_sets_auth_error_and_clears_stale_data():
    src = _read("composables/useGlobalWorkersState.js")
    assert "const authError = ref('')" in src
    assert "function noteAuthError" in src
    assert "if (refreshInFlight || authError.value) return" in src
    assert "authError.value = ''" in src
    assert "noteAuthError(e)" in src
    assert "selected.value = null" in src
    assert "sandboxProvider.value = null" in src
    assert "authError," in src  # returned/exported
    api = _read("composables/useAdminApi.js")
    assert "export function isAdminAuthError" in api
    assert "err.status === 401 || err.status === 403" in api
    assert "export function reloginAdmin" in api


def test_actions_polling_stops_on_auth_error_and_scan_soft_queues():
    src = _read("composables/useGlobalWorkersActions.js")
    assert "isAdminAuthError" in src
    assert "function noteAuthError" in src
    scan = src[src.index("async function scan()"):src.index("async function scan()") + 2200]
    assert "providerActionReady(selected)" not in scan.split("try {")[0]
    assert "NO_SCAN_EXECUTOR" in scan and "scan_queued_for_worker" in scan
    poll = src[src.index("async function pollJob"):src.index("async function pollJob") + 2200]
    assert "noteAuthError(e)" in poll and "clearTimeout(scanTimer)" in poll
    probe = src[src.index("async function pollProbeJobs"):src.index("async function pollProbeJobs") + 3200]
    assert "noteAuthError(e)" in probe and "clearProbePolling()" in probe


def test_ui_has_auth_banner_relogin_and_overview_states():
    tabs = _read("views/AdminGlobalWorkersTabs.vue")
    assert "reloginAdmin" in tabs
    assert "gw-auth-banner" in tabs and "gw-auth-error" in tabs
    assert 'tr(\'auth_expired_title\')' in tabs and 'tr(\'relogin\')' in tabs
    assert ":auth-error=\"authError\"" in tabs
    overview = _read("views/components/AdminGlobalWorkers/OverviewLanding.vue")
    for token in ["authError", "loadError", "loading", "relogin", "gw-landing-auth-error", "overview_loading"]:
        assert token in overview
    assert "providers.length" in overview[overview.index("<template v-else>"):]
    for f in ("ProviderList.vue", "WorkerList.vue"):
        src = _read("views/components/AdminGlobalWorkers/" + f)
        assert "authError" in src
        assert "!authError" in src
    panel = _read("views/components/AdminGlobalWorkers/TemplatePanel.vue")
    button = [l for l in panel.splitlines() if "scan_queue_tip" in l or ":disabled=\"busy || scanActive" in l]
    assert button
    assert ":disabled=\"busy || scanActive\"" in panel
    assert "providerActionReady(selected)" not in panel.split("@click=\"scan\"")[0].splitlines()[-1]


def test_locale_keys_present_in_both_languages():
    for lang in ("zh", "en"):
        p = ROOT / f"src/api/frontend/shell/locales/{lang}/admin.json"
        gw = json.loads(p.read_text(encoding="utf-8"))["global_workers"]
        for key in ("auth_expired_title", "auth_expired_hint", "relogin",
                    "overview_loading", "overview_error_title",
                    "scan_queued_for_worker", "scan_queue_tip"):
            assert isinstance(gw.get(key), str) and gw[key].strip(), (lang, key)