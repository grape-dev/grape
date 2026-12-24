
import importlib
import importlib.util
import os
import sys
import warnings

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))

from fastapi import APIRouter, FastAPI

from src.api import server_common
from src.api.openapi import _iter_routes


def _ops(app):
    out = []
    for route in app.routes:
        for r in _iter_routes(route):
            for m in (getattr(r, "methods", None) or set()):
                out.append((str(m).upper(), getattr(r, "path", None)))
    return out


@pytest.fixture(scope="module")
def mgmt_app():
    os.environ.setdefault("GRAPE_AUTO_DETECT_URL", "false")
    return importlib.import_module("src.api.grape_server").app


def _gate_script():
    path = os.path.join(ROOT, "scripts", "check-openapi-endpoints.py")
    spec = importlib.util.spec_from_file_location("check_openapi_endpoints_3757", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod



class TestMgmtRouteRegistryUnique:
    def test_no_duplicate_route_registration(self, mgmt_app):
        ops = _ops(mgmt_app)
        dup = sorted({o for o in ops if ops.count(o) > 1})
        assert dup == [], f"duplicate route registrations remain: {dup}"
        assert len(ops) == len(set(ops))

    def test_contract_surface_operation_ids_unique(self, mgmt_app):
        ids = []
        for route in mgmt_app.routes:
            for r in _iter_routes(route):
                if getattr(r, "include_in_schema", True) is False:
                    continue
                path = getattr(r, "path", "") or ""
                if not str(path).startswith("/api/"):
                    continue
                oid = getattr(r, "operation_id", None)
                if oid:
                    ids.append(oid)
        dup = sorted({i for i in ids if ids.count(i) > 1})
        assert dup == [], f"duplicate operationId remains: {dup[:10]}"

    def test_no_duplicate_operation_id_warning_on_render(self, mgmt_app):
        from fastapi.openapi.utils import get_openapi

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            schema = get_openapi(title="grape-mgmt", version="test",
                                 routes=mgmt_app.routes)
        dup = [str(w.message) for w in caught if "Duplicate Operation ID" in str(w.message)]
        assert dup == [], f"schema render still warns: {dup[:5]}"
        ops = [(m, p) for p, methods in (schema.get("paths") or {}).items()
               for m in methods]
        assert len(ops) == len(set(ops))

    def test_servers_contract_surface_matches_route_table(self, mgmt_app):
        assert server_common.route_registry_conflicts(mgmt_app) == []



class TestUnionRegistrationKeepsEndpoints:
    @pytest.mark.parametrize("method,path", [
        ("GET", "/api/obs/overview"),
        ("GET", "/api/runtime/install"),
        ("GET", "/api/categories/tree"),
        ("GET", "/api/im/status"),
        ("GET", "/api/takeover/sessions"),
        ("GET", "/api/runtime/tasks/{task_id}/state"),
        ("PUT", "/api/runtime/runtimes/{runtime_id}/tags"),
    ])
    def test_endpoint_still_registered(self, mgmt_app, method, path):
        assert (method, path) in set(_ops(mgmt_app)), f"{method} {path} lost after merge"



def _router(path: str, operation_id: str = None, name: str = "handler"):
    router = APIRouter()

    @router.get(path, operation_id=operation_id, name=name)
    async def _h():
        return {}

    return router


class TestStartupAssertionFailFast:
    def test_clean_app_passes(self):
        app = FastAPI()
        app.include_router(_router("/api/x/y", "x_y"))
        assert server_common.route_registry_conflicts(app) == []
        server_common.assert_route_registry_unique(app)

    def test_same_router_included_twice_raises(self):
        app = FastAPI()
        router = _router("/api/x/dup")
        app.include_router(router)
        app.include_router(router)
        with pytest.raises(server_common.RouteRegistryConflict) as ei:
            server_common.assert_route_registry_unique(app)
        assert "/api/x/dup" in str(ei.value)

    def test_duplicate_operation_id_on_distinct_paths_raises(self):
        app = FastAPI()
        app.include_router(_router("/api/x/a", "same_id", "a"))
        app.include_router(_router("/api/x/b", "same_id", "b"))
        with pytest.raises(server_common.RouteRegistryConflict) as ei:
            server_common.assert_route_registry_unique(app)
        assert "same_id" in str(ei.value)

    def test_grape_server_wires_startup_assertion(self):
        src = open(os.path.join(ROOT, "src", "api", "grape_server.py"),
                   encoding="utf-8").read()
        assert "assert_route_registry_unique(app)" in src
        assert "for r in [" not in src



class TestCiGateSeesIncludedRouterWrappers:
    def test_gate_flags_duplicate_router(self):
        gate = _gate_script()
        app = FastAPI()
        router = _router("/api/x/dup")
        app.include_router(router)
        app.include_router(router)
        errors = gate.check_route_registration_unique(app.routes)
        assert any("/api/x/dup" in e for e in errors), errors

    def test_gate_flags_duplicate_operation_id(self):
        gate = _gate_script()
        app = FastAPI()
        app.include_router(_router("/api/x/a", "same_id", "a"))
        app.include_router(_router("/api/x/b", "same_id", "b"))
        errors = gate.check_app_operation_ids_unique(app.routes, "synthetic")
        assert any("same_id" in e for e in errors), errors

    def test_gate_covers_all_process_entries(self):
        gate = _gate_script()
        apps = {}
        for name in ("grape_server", "grape_event_server",
                     "grape_worker_server", "grape_insight_server"):
            apps[name] = importlib.import_module(f"src.api.{name}").app
        assert gate.check_process_apps_route_registry(apps) == []



class TestIncludeSelectedExcludeOps:
    def test_exclude_ops_skips_covered_pairs(self):
        app = FastAPI()
        router = _merge(_router("/api/x/keep"), _router("/api/x/skip"))
        server_common.include_selected(app, router, methods={"GET"},
                                       exclude_ops={("GET", "/api/x/skip")})
        paths = {p for _, p in _ops(app)}
        assert "/api/x/keep" in paths
        assert "/api/x/skip" not in paths


def _merge(*routers):
    merged = APIRouter()
    for r in routers:
        for route in r.routes:
            merged.routes.append(route)
    return merged
