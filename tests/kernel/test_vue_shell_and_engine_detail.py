import os
import re

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
INDEX_HTML = os.path.join(ROOT, "src", "api", "frontend", "shell", "index.html")
SETTINGS_PY = os.path.join(ROOT, "src", "domains", "mgmt", "routes", "settings.py")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_vue_chunks_carry_cache_busting_version():
    html = _read(INDEX_HTML)
    for chunk in ("issues-view", "dashboard-view", "runtimes-view", "event-view"):
        m = re.search(r"/static-vue/viewjs/%s\.js\?v=(\d+)" % re.escape(chunk), html)
        assert m, f"index.html 缺少 {chunk}.js 的版本化引用"
        assert int(m.group(1)) >= 1


def test_engine_detail_endpoint_still_exposed():
    src = _read(SETTINGS_PY)
    assert "get_agent_runtime_detail" in src, "settings.py 缺少详情端点函数"
    assert 'operation_id="settings_agent_runtime_detail"' in src, "详情端点 operation_id 缺失"
    assert "get_agent_runtimes(user=user, page=1, page_size=0" in src, "未复用列表可见性口径"
    assert "status_code=404" in src, "不可见/未命中应 404"
