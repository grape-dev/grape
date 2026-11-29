"""评审收敛项守卫（不回退）。
1. 自检阈值必须是「0 条」才清 currentRepo（<2 会误伤单仓账号）；
2. 诊断只打 console，不再把客户端缓存写进 /api/health 查询串；
3. getAccountWide 死 API 已删除；
4. 0 托管仓库账号的看门狗不得空转重试。
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
APP = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "app.js")
API = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "api.js")


def _app():
    return open(APP, encoding="utf-8").read()


def _api():
    return open(API, encoding="utf-8").read()


def test_self_heal_only_on_fully_empty_list():
    s = _app()
    assert "if (_realOpts === 0)" in s, "自检清缓存的阈值必须是 0 条"
    assert "if (_realOpts < 2)" not in s, "不能再用 <2 的阈值（单仓账号会被清 currentRepo）"


def test_no_client_state_in_server_log():
    s = _app()
    assert "client_diag" not in s, "诊断不得再写 /api/health 查询串"
    assert "console.warn('[sidebar] empty repo list'" in s


def test_dead_account_wide_api_removed():
    s = _api()
    assert "getAccountWide" not in s, "死 API 应删除，避免误用"
    assert "_getAccountWide" not in s


def test_watchdog_stops_for_zero_repo_account():
    s = _app()
    assert "_sidebarEmptyConfirmed" in s
    body = s[s.index("function _watchSidebarFill"):]
    body = body[:body.index("function init(")]
    assert "_sidebarEmptyConfirmed" in body, "0 仓库账号必须停止重试"
