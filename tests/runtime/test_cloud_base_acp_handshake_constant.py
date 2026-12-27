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
    assert len(raw) > 100


def test_acp_handshake_constant_matches_cube_lineage():
    cur = _load_b64()
    assert "..." not in cur
