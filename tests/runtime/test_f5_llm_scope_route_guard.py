import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "domains" / "runtime" / "routes" / "runtime.py"


def _src() -> str:
    return SRC.read_text(encoding="utf-8")


def test_no_in_sql_json_extract_join():
    src = _src()
    code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
    offenders = [ln for ln in code_lines if "json_extract(" in ln]
    assert not offenders, (
        "json_extract 出现在 runtime.py 代码行——F-5 缺陷形态回潮风险"
        "(MariaDB 返回带引号 JSON 串，拆库后 JOIN 恒 miss 静默回落 user 级凭据)：\n"
        + "\n".join(offenders[:5])
    )


def test_scope_route_uses_python_side_parse_and_public_lookup():
    src = _src()
    assert re.search(r'json\.loads\([^)\n]*\)[^\n]*provider_id', src), \
        "scope 路由未走 Python 侧 json.loads 取 provider_id"
    code_lines = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
    assert not any("grape_t_sandbox_provider_config" in ln for ln in code_lines), (
        "runtime.py 又直查了 mgmt 域的 grape_t_sandbox_provider_config——"
        "应走 mgmt.public.sandbox_provider_credential_id()")
    assert "sandbox_provider_credential_id" in src, \
        "scope 路由未通过 mgmt public 解析 provider 的 credential_id"
    assert "scope, repo_key FROM runtime_credentials" in src, \
        "scope/repo_key 应在本域 runtime_credentials 上取"
    assert '"llm_cred_missing": True' in src and '"llm_cred_source": "env_error"' in src, \
        "env 组装失败仍可能静默返回空 env（缺 llm_cred_missing 失败标记）"


def test_no_int_coercion_on_provider_id():
    src = _src()
    idx = src.find('.get("provider_id")')
    assert idx != -1, "provider_id 取值行缺失——锚点失效，需按当前实现重锚"
    line_start = src.rfind("\n", 0, idx) + 1
    line_end = src.find("\n", idx)
    value_line = src[line_start:line_end]
    assert "provider_id" in value_line, "锚点未落在 provider_id 取值行上"
    assert "int(" not in value_line, \
        "provider_id 被 int() 强转——UUID provider 行会异常回落 user 级"
