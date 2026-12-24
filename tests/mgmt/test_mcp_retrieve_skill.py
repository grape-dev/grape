import json
import subprocess
import os

MCP_SERVER = "/opt/grape/.codeartsdoer/huaweicloud-plugins/src/mcp-server.mjs"

INIT_MSG = json.dumps({
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1.0"},
    },
})


def _mcp_call(skill_name: str) -> dict:
    call_msg = json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {
            "name": "huaweicloud_retrieve_skill",
            "arguments": {"name": skill_name},
        },
    })
    proc = subprocess.run(
        ["node", MCP_SERVER],
        input=INIT_MSG + "\n" + call_msg + "\n",
        capture_output=True, text=True, timeout=10,
    )
    for line in proc.stdout.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("id") == 2:
            text = d.get("result", {}).get("content", [{}])[0].get("text", "{}")
            return json.loads(text)
    return {"ok": False, "error": f"no response for {skill_name}"}


class TestRetrieveSkillPack:

    def test_parent_pack_retrievable(self):
        result = _mcp_call("huawei-cloud")
        assert result["ok"] is True, f"huawei-cloud failed: {result.get('error')}"
        assert "华为云" in result["content"]
        assert "22" in result["content"]


class TestRetrieveSubSkill:

    def test_huawei_ecs(self):
        result = _mcp_call("huawei-ecs")
        assert result["ok"] is True, f"huawei-ecs: {result.get('error')}"
        assert "ECS" in result["content"] or "ecs" in result["content"].lower()
        assert len(result.get("references", [])) == 4

    def test_huawei_obs(self):
        result = _mcp_call("huawei-obs")
        assert result["ok"] is True, f"huawei-obs: {result.get('error')}"
        assert "OBS" in result["content"] or "obs" in result["content"].lower()
        assert len(result.get("references", [])) == 5

    def test_huawei_vpc(self):
        result = _mcp_call("huawei-vpc")
        assert result["ok"] is True, f"huawei-vpc: {result.get('error')}"
        assert "VPC" in result["content"] or "vpc" in result["content"].lower()
        assert len(result.get("references", [])) == 3

    def test_huawei_iam(self):
        result = _mcp_call("huawei-iam")
        assert result["ok"] is True, f"huawei-iam: {result.get('error')}"
        assert "IAM" in result["content"] or "iam" in result["content"].lower()

    def test_huawei_cce(self):
        result = _mcp_call("huawei-cce")
        assert result["ok"] is True, f"huawei-cce: {result.get('error')}"
        assert "CCE" in result["content"] or "cce" in result["content"].lower()


class TestRetrieveNonexistent:

    def test_nonexistent_returns_error_with_available(self):
        result = _mcp_call("nonexistent-skill")
        assert result["ok"] is False
        assert "not found" in result.get("error", "").lower()
        assert "huawei-cloud" in result.get("error", "")


class TestNoEISDIR:

    def test_parent_pack_no_eisdir(self):
        result = _mcp_call("huawei-cloud")
        assert result["ok"] is True
        assert "EISDIR" not in result.get("error", "")
