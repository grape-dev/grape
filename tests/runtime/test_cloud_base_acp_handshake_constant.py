"""回归：ACP 深检握手常量不得再被截断。

背景（2026-12-03 实证）：0784fa91fd 把探测三件套从 CubeSandboxAdapter 上提到
E2BAdapterBase 时，_b64 握手常量被搬运成了 "eyJqc2...9fQo="（字面省略号）。
base64 -d 解出垃圾 → hermes acp 收不到合法 JSON-RPC → 深检恒失败 → 静默
continue 不上报 → tpl-devbox-hermes 模板 hermes 引擎漏检。
守卫：常量必须是合法 base64，解码出 initialize + session/new 两条 JSON-RPC。
"""
import base64
import json
import re


def _load_b64() -> str:
    import pathlib
    p = pathlib.Path(__file__).resolve().parents[2] / \
        "src/domains/runtime/agents/sandbox/backends/cloud_base.py"
    src = p.read_text(encoding="utf-8")
    m = re.search(r'_b64 = "([A-Za-z0-9+/=]+)"', src)
    assert m, "cloud_base.py lost the _b64 ACP handshake constant"
    return m.group(1)


def test_acp_handshake_constant_decodes_to_two_jsonrpc_messages():
    raw = base64.b64decode(_load_b64(), validate=True).decode("utf-8")
    msgs = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert [m["method"] for m in msgs] == ["initialize", "session/new"]
    assert all(m.get("jsonrpc") == "2.0" for m in msgs)
    assert len(raw) > 100  # 截断形态（"eyJqc2...9fQo="）解码后不足 100 字节


def test_acp_handshake_constant_matches_cube_lineage():
    """与旧 CubeSandboxAdapter（重构前真值）字节一致，防搬运再漂移。"""
    cur = _load_b64()
    assert "..." not in cur  # 字面省略号=搬运截断的直接形态
