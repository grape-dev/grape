import os
import pytest


def test_install_endpoint_returns_script():
    from fastapi.testclient import TestClient
    from src.api.main import app
    client = TestClient(app)
    r = client.get("/api/runtime/install")
    assert r.status_code == 200
    assert "text/plain" in r.headers.get("content-type", "")
    body = r.text
    assert "install-worker" in body
    assert "--token" in body
    assert "runtime-agent.service" in body
    assert "RUNTIME_SERVER_URL" in body
    assert "RUNTIME_TOKEN=$TOKEN" in body


def test_install_script_exists_on_disk():
    p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.sh")
    assert os.path.isfile(p), "scripts/install-worker.sh 应存在"
    content = open(p, encoding="utf-8").read()
    assert "install-worker" in content
    assert "python3.12" in content or "python3.11" in content
    assert "RUNTIME_TOKEN=$TOKEN" in content
    assert "RUNTIME_SERVER_URL=$SERVER" in content
    assert "runtime-agent" in content


def test_install_ps1_endpoint_returns_script():
    from fastapi.testclient import TestClient
    from src.api.main import app
    client = TestClient(app)
    r = client.get("/api/runtime/install.ps1")
    assert r.status_code == 200
    assert "text/plain" in r.headers.get("content-type", "")
    body = r.text
    assert "install-worker" in body
    assert "Token" in body or "-Token" in body
    assert "RUNTIME_SERVER_URL" in body
    assert "src.domains.runtime.engine.agent" in body
    assert "rta_" not in body or "rta_" in body.split("$Token")[0]


def test_install_ps1_script_exists_on_disk():
    p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")
    assert os.path.isfile(p), "scripts/install-worker.ps1 应存在"
    content = open(p, encoding="utf-8").read()
    assert "install-worker" in content
    assert "Token" in content
    assert "RUNTIME_SERVER_URL" in content
    assert "runtime-agent" in content
    assert "venv" in content
    assert "Start-Process" in content


def test_start_worker_ps1_exists_on_disk():
    p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "start-worker.ps1")
    assert os.path.isfile(p), "scripts/start-worker.ps1 应存在"
    content = open(p, encoding="utf-8").read()
    assert "src.domains.runtime.engine.agent" in content
    assert "Restart" in content or "restart" in content.lower()
    assert "daemon" in content.lower() or "NoDaemon" in content



class TestVenvSelfHealing:

    def test_install_sh_has_pip_health_check(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.sh")
        content = open(p, encoding="utf-8").read()
        assert "pip --version" in content or "_venv_pip_ok" in content
        assert "ensurepip" in content
        assert "get-pip" in content or "bootstrap.pypa.io" in content
        assert "rm -rf" in content and "venv" in content.lower()

    def test_install_ps1_has_pip_health_check(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")
        content = open(p, encoding="utf-8").read()
        assert "_VenvPipOk" in content or "pip --version" in content
        assert "ensurepip" in content
        assert "get-pip" in content or "bootstrap.pypa.io" in content
        assert "Rebuild" in content or "rebuild" in content

    def test_install_sh_three_level_progression(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.sh")
        content = open(p, encoding="utf-8").read()
        assert "[1/3]" in content
        assert "[2/3]" in content
        assert "[3/3]" in content



class TestInstallPs1Bom:

    def test_install_ps1_endpoint_returns_bom(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.get("/api/runtime/install.ps1")
        assert r.status_code == 200
        raw = r.content
        assert raw[:3] != b"\xef\xbb\xbf", "install.ps1 response must NOT start with BOM (breaks [scriptblock]::Create)"
        assert raw[:1] == b"#", "install.ps1 should start with comment header"

    def test_start_worker_ps1_endpoint_returns_bom(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        client = TestClient(app)
        r = client.get("/api/runtime/start-worker.ps1")
        assert r.status_code == 200
        raw = r.content
        assert raw[:3] == b"\xef\xbb\xbf", "start-worker.ps1 response should start with UTF-8 BOM (file scenario)"

    def test_install_ps1_log_messages_are_ascii(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")
        content = open(p, encoding="utf-8").read()
        import re
        log_fail_lines = re.findall(r'(?:Log|Fail)\s*"([^"]*)"', content)
        for msg in log_fail_lines:
            non_ascii = [c for c in msg if ord(c) > 127]
            assert not non_ascii, f"Log/Fail message contains non-ASCII: {msg}"

    def test_worker_requirements_are_ascii(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "requirements-worker.txt")
        raw = open(p, "rb").read()
        bad = sorted({b for b in raw if b > 0x7F})
        assert not bad, (
            "requirements-worker.txt contains non-ASCII bytes; it is shipped in "
            "the worker package and must stay ASCII-only (Issue #1409): "
            + ", ".join(f"0x{b:02x}" for b in bad)
        )

    def test_install_ps1_pythonutf8_scoped_to_pip_calls(self):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "install-worker.ps1")
        content = open(p, encoding="utf-8").read()
        assert '$env:PYTHONUTF8 = "1"' in content, "PYTHONUTF8=1 sentinel missing"
        fn_start = content.index("function Invoke-PipQuiet")
        fn_end = content.index("}", content.index("return $exitCode", fn_start))
        outside = content[:fn_start] + content[fn_end:]
        assert '$env:PYTHONUTF8 = "1"' not in outside, (
            "PYTHONUTF8=1 must only be set inside Invoke-PipQuiet (restore after "
            "each call), not at script top level where the resident worker daemon "
            "inherits it"
        )
        body = content[fn_start:fn_end]
        assert "prevUTF8" in body and "Remove-Item Env:PYTHONUTF8" in body

