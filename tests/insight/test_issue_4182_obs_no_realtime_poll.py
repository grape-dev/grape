import os

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FRONTEND_SRC = os.path.join(REPO_ROOT, "src", "api", "frontend")
OBS_VUE = os.path.join(
    FRONTEND_SRC, "app", "src", "views", "ObservabilityView.vue"
)


def _obs_source() -> str:
    with open(OBS_VUE, encoding="utf-8") as fh:
        return fh.read()


def test_observability_no_health_realtime_call():
    src = _obs_source()
    assert "/health/realtime" not in src
    assert "rtData" not in src


def test_no_frontend_source_calls_health_realtime():
    hits = []
    for base, _dirs, files in os.walk(FRONTEND_SRC):
        for name in files:
            if not name.endswith((".vue", ".js", ".ts")):
                continue
            path = os.path.join(base, name)
            with open(path, encoding="utf-8", errors="ignore") as fh:
                if "/health/realtime" in fh.read():
                    hits.append(os.path.relpath(path, REPO_ROOT))
    assert hits == [], hits


def test_refresh_obs_only_reads_ops_overview():
    src = _obs_source()
    assert "API()\n      .get('/dashboard/ops/overview' + repoParam)" in src or (
        ".get('/dashboard/ops/overview' + repoParam)" in src
    )
    assert "Promise.all" not in src.split("function refreshObs", 1)[1].split(
        "const realOps", 1
    )[0]


def test_fallback_ops_marks_all_sections_unknown():
    src = _obs_source()
    body = src.split("function fallbackOps", 1)[1].split(
        "const opsDegraded", 1
    )[0]
    assert "function fallbackOps()" in src
    assert "tasks: null" in body
    assert "runtimes: null" in body
    assert "workers: null" in body
    assert "|| 0" not in body


def test_ops_failed_at_set_even_without_previous_snapshot():
    src = _obs_source()
    body = src.split("function refreshObs", 1)[1].split("const realOps", 1)[0]
    assert "opsFailedAt.value = new Date().toLocaleTimeString('zh-CN')" in body
    assert "else if (opsData.value)" not in body


def test_task_kpis_use_kpi_val_for_unknown():
    src = _obs_source()
    assert "kpiVal(taskStats.total)" in src
    assert "kpiVal(taskStats.completed)" in src
    assert "kpiVal(taskStats.in_progress)" in src
    assert "kpiVal(taskStats.failed)" in src
    assert "taskStats.total || 0" not in src
    assert "taskStats.completed || 0" not in src


def test_internal_health_realtime_loopback_gate_preserved():
    path = os.path.join(REPO_ROOT, "src", "api", "health_endpoints.py")
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    assert '@app.get("/health/realtime")' in src
    assert "_is_loopback" in src
