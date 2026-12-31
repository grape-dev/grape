import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "src/api/frontend/app"
COMPOSABLES = APP / "src/composables"
FORM = APP / "src/views/components/AdminGlobalWorkers/ProviderForm.vue"
DYNAMIC_FIELDS = APP / "src/views/components/AdminGlobalWorkers/ProviderDynamicFields.vue"
PLATFORM_FIELDS = COMPOSABLES / "adminPlatformFields.js"


def _run_node(script: str):
    node = shutil.which("node")
    assert node, "node is required for frontend behavior tests"
    wrapped = ("(async()=>{" + script + "})()"
               ".catch(e=>{console.error(e);process.exit(1)})")
    proc = subprocess.run(
        [node, "--input-type=module", "-e", wrapped],
        cwd=str(APP), capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_admin_api_routes_absolute_and_relative_paths():
    module = (COMPOSABLES / "useAdminApi.js").as_uri()
    result = _run_node(
        "const calls=[];"
        "globalThis.localStorage={getItem:()=>'',setItem:()=>{},removeItem:()=>{}};"
        "globalThis.fetch=async (url)=>{calls.push(url);"
        "return {ok:true,status:200,json:async()=>({ok:true})}};"
        f"const {{ createAdminApi }} = await import({module!r});"
        "const { api } = createAdminApi((k)=>k);"
        "await api('/api/settings/sandbox-platforms');"
        "await api('/global-workers');"
        "console.log(JSON.stringify(calls));")
    assert result == ["/api/settings/sandbox-platforms", "/api/admin/global-workers"]


def test_global_provider_form_is_driven_by_platform_registry():
    from src.domains.runtime.agents.sandbox.backends.agentsphere import (
        AgentSphereAdapter,
    )

    schema = AgentSphereAdapter().ui_schema().to_dict()
    assert schema["groups"]
    assert all(group["title_key"] for group in schema["groups"])
    assert all(field["label_key"] for group in schema["groups"] for field in group["fields"])
    form = FORM.read_text(encoding="utf-8")
    assert "ProviderDynamicFields" in form and "groupsFor(pform.platform)" in form
    assert "schemaFieldLabel" in DYNAMIC_FIELDS.read_text(encoding="utf-8")
    assert "field.label_key" in PLATFORM_FIELDS.read_text(encoding="utf-8")
    module = (COMPOSABLES / "adminPlatformFields.js").as_uri()
    filtered = _run_node(
        f"const {{ filterProviderFields }} = await import({module!r});"
        "console.log(JSON.stringify(filterProviderFields(["
        "{name:'sandbox_domain'},{name:'gateway_url'},{name:'proxy_port'},{name:'secure'}])));")
    assert [f["name"] for f in filtered] == ["gateway_url", "secure"]

    module = PLATFORM_FIELDS.as_uri()
    empty = _run_node(
        "globalThis.I18N={t:(k)=>k};"
        f"const m = await import({module!r});"
        "console.log(JSON.stringify(["
        "m.schemaFieldHelp({name:'x'}),"
        "m.schemaFieldPlaceholder({name:'x'}),"
        "m.schemaOptionLabel({}),"
        "m.schemaGroupTitle({})]));")
    assert empty == ["", "", "", ""], empty


def test_platform_list_auth_contract():
    from src.api.deps import require_no_session_token, require_no_session_token_or_admin
    from src.domains.mgmt.routes import settings

    dependency = settings.list_sandbox_platforms.__defaults__[0].dependency
    assert dependency is require_no_session_token_or_admin
    assert dependency is not require_no_session_token

    admin = {"id": 1, "username": "admin", "token_type": "admin"}
    assert require_no_session_token_or_admin(admin) is admin
    with pytest.raises(HTTPException) as exc:
        require_no_session_token_or_admin({"id": "u1", "auth_type": "session_token"})
    assert exc.value.status_code == 403
