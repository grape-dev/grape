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
