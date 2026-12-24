
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest


def _bound(monkeypatch, names):
    import src.kernel.ports._base as base

    monkeypatch.setattr(base, "bound_names", lambda: list(names))


class TestAssemblySelfcheck:
    def test_ok_when_ports_bound_and_modules_importable(self, monkeypatch):
        from src.kernel import assembly_selfcheck as sc

        _bound(monkeypatch, ("vcs_cards", "vcs_provider", "pipeline"))
        report = sc.check_assembly(role="test")
        assert report["ok"] is True
        assert report["missing_ports"] == []
        assert report["missing_modules"] == []

    def test_missing_port_reported_and_degradable(self, monkeypatch):
        from src.kernel import assembly_selfcheck as sc

        _bound(monkeypatch, ())
        report = sc.check_assembly(required_ports=("vcs_cards",), role="test")
        assert report["ok"] is False
        assert report["missing_ports"] == ["vcs_cards"]
        assert "vcs_cards" in report["hint"]
        assert sc.enforce(report, log=None, fail_fast=False) is False

    def test_missing_module_always_fail_fast(self, monkeypatch):
        from src.kernel import assembly_selfcheck as sc

        _bound(monkeypatch, ("vcs_cards", "vcs_provider", "pipeline"))
        report = sc.check_assembly(
            required_modules=("src.api.module_that_does_not_exist_4887",), role="test")
        assert report["ok"] is False
        assert report["missing_modules"][0]["module"] == \
            "src.api.module_that_does_not_exist_4887"
        with pytest.raises(SystemExit):
            sc.enforce(report, log=None, fail_fast=False)

    def test_attribution_for_exception_port_and_module(self):
        from src.kernel import assembly_selfcheck as sc
        from src.kernel.ports._base import PortNotBound

        port_exc = PortNotBound("vcs_cards")
        info = sc.attribution_for_exception(port_exc)
        assert info["port"] == "vcs_cards"
        assert info["error_type"] == "PortNotBound"
        assert "kernel port 'vcs_cards' is not bound" in info["message"]

        mod_exc = ModuleNotFoundError("No module named 'src.domains.runtime.pipeline_status'")
        info2 = sc.attribution_for_exception(mod_exc)
        assert info2["module"] == "src.domains.runtime.pipeline_status"
        assert info2["error_type"] == "ModuleNotFoundError"
        assert "port" not in info2

        name_exc = NameError("name 'x' is not defined")
        assert "port" not in sc.attribution_for_exception(name_exc)

    def test_extract_from_message(self):
        from src.kernel import assembly_selfcheck as sc

        got = sc.extract_from_message(
            "A2A 请求处理异常：kernel port \"vcs_cards\" is not bound for provider 'gitcode'")
        assert got["port"] == "vcs_cards"
        got2 = sc.extract_from_message("No module named 'src.domains.runtime.pipeline_status'")
        assert got2["module"] == "src.domains.runtime.pipeline_status"


class TestFailureInfoAttribution:
    def test_build_failure_info_extracts_port_and_module(self):
        from src.domains.runtime.agents.failure_info import build_failure_info, parse_failure_info

        fi = build_failure_info(
            error_type="PortNotBound", phase="dispatch",
            message="kernel port 'vcs_cards' is not bound for provider 'gitcode'")
        assert fi["port"] == "vcs_cards"
        assert parse_failure_info(fi)["port"] == "vcs_cards"

        fi2 = build_failure_info(
            error_type="ModuleNotFoundError", phase="dispatch",
            message="No module named 'src.domains.runtime.pipeline_status'")
        assert fi2["module"] == "src.domains.runtime.pipeline_status"

    def test_from_exception_records_first_frame(self):
        from src.kernel.ports._base import PortNotBound
        from src.domains.runtime.agents.failure_info import failure_info_from_exception

        try:
            raise PortNotBound("vcs_cards")
        except PortNotBound as exc:
            fi = failure_info_from_exception(exc)
        assert fi["port"] == "vcs_cards"
        assert fi["first_frame"]
        assert " in " in fi["first_frame"]

    def test_generic_upstream_error_classified(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit

        fi = failure_info_for_exit(
            None, "Unexpected server error. Check server logs for details.", 1)
        assert fi["error_type"] == "UpstreamServerError"


class TestWorkerPackageManifest:
    def test_manifest_covers_pipeline_status(self):
        from src.kernel import worker_package as wp

        assert "src/domains/runtime/pipeline_status.py" in wp.MANIFEST
        wp.assert_worker_import_coverage()

    def test_coverage_guard_rejects_missing_entry(self):
        from src.kernel import worker_package as wp

        with pytest.raises(RuntimeError):
            wp.assert_worker_import_coverage(manifest=["src/__init__.py"])

    def test_manifest_covers_contracts_wiring(self):
        from src.kernel import worker_package as wp

        assert "src/api/contracts_wiring.py" in wp.MANIFEST
        assert "src.api.contracts_wiring" in wp.WORKER_REQUIRED_IMPORTS
        with pytest.raises(RuntimeError, match="contracts_wiring"):
            wp.assert_worker_import_coverage(
                manifest=[m for m in wp.MANIFEST if m != "src/api/contracts_wiring.py"])
        wp.assert_worker_import_coverage()


class TestRequireCardAttribution:
    def test_card_resolution_failure_keeps_port_and_cause(self, monkeypatch):
        from src.domains.mgmt.vcs import base
        from src.kernel.ports._base import PortNotBound

        def _boom(provider):
            raise ModuleNotFoundError("No module named 'src.domains.runtime.vcs.missing_4887'")

        monkeypatch.setattr(base._vcs_cards, "get_platform_card", _boom)
        with pytest.raises(PortNotBound) as ei:
            base._require_card("gitcode")
        msg = str(ei.value)
        assert "vcs_cards" in msg
        assert "provider='gitcode'" in msg
        assert "ModuleNotFoundError" in msg
        assert "src.domains.runtime.vcs.missing_4887" in msg

    def test_port_not_bound_reraised_without_rewrap(self, monkeypatch):
        from src.domains.mgmt.vcs import base
        from src.kernel.ports._base import PortNotBound

        original = PortNotBound("vcs_cards", hint="端口未绑定（本进程未装配）")

        def _boom(provider):
            raise original

        monkeypatch.setattr(base._vcs_cards, "get_platform_card", _boom)
        with pytest.raises(PortNotBound) as ei:
            base._require_card("gitcode")
        assert ei.value is original
        assert "端口可能已绑定" not in str(ei.value)


class TestA2AAssemblyPreflight:
    @pytest.fixture(scope="class", autouse=True)
    def _init_db(self):
        from src.api.db_setup import init_database

        init_database()

    def _client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app

        return TestClient(app)

    def _body(self):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo4887",
                "account": "owner",
                "issue_number": "1",
                "context": "Issue #4887 装配自检回归",
            },
        }

    def test_preflight_rejects_with_structured_failure(self, monkeypatch):
        client = self._client()
        import src.kernel.assembly_selfcheck as sc

        monkeypatch.setattr(sc, "check_assembly", lambda **kw: {
            "ok": False,
            "role": "event",
            "missing_ports": ["vcs_cards"],
            "missing_modules": [{
                "module": "src.domains.runtime.pipeline_status",
                "error_type": "ModuleNotFoundError",
                "message": "No module named 'src.domains.runtime.pipeline_status'",
            }],
            "hint": "端口未绑定：vcs_cards；关键模块无法导入：src.domains.runtime.pipeline_status",
        })
        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 503
        data = resp.json()
        assert data["error_code"] == "A2A_ASSEMBLY_UNAVAILABLE"
        assert data["missing_ports"] == ["vcs_cards"]
        assert data["failure_info"]["port"] == "vcs_cards"
        assert data["failure_info"]["module"] == "src.domains.runtime.pipeline_status"
        assert "PortNotBound" not in resp.text
