"""Issue #7586：后端 install 原因自由文本收敛为稳定枚举码，供前端 i18n 映射。"""
from src.domains.contracts.local.runtime_local import derive_install_reason_code


def test_derive_install_reason_codes():
    assert derive_install_reason_code("") == ""
    assert derive_install_reason_code("backend CLI not found / engine not installed") == "cli_missing"
    assert derive_install_reason_code("codex CLI not found in PATH") == "cli_missing"
    assert derive_install_reason_code("permission denied") == "permission_denied"
    assert derive_install_reason_code("probe timed out") == "probe_timeout"
    assert derive_install_reason_code("probe failed: exit 1") == "probe_failed"
    assert derive_install_reason_code("something odd") == "unavailable"


def test_runtimes_settings_rows_include_reason_code():
    """settings 出口 _rows_to_runtimes 必须输出枚举 reason_code（审查第 6 轮 D1）。"""
    from src.domains.mgmt.user.db import _rows_to_runtimes
    from src.domains.runtime.public import RUNTIME_COL_INDEX as rci

    row = [None] * (max(rci.values()) + 1)
    row[0] = "rid-7586"
    row[rci["name"]] = "cli-codex"
    row[rci["backend_reason"]] = "codex CLI not found in PATH"
    out = _rows_to_runtimes([tuple(row)])
    assert out[0]["reason"] == "codex CLI not found in PATH"
    assert out[0]["reason_code"] == "cli_missing"
