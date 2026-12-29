import importlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT_COPIES = (
    ROOT / "help" / "api" / "openapi-baseline.json",
    ROOT / "src" / "api" / "frontend" / "shell" / "openapi.json",
)
REQUEST_MODELS = (
    ("src.domains.mgmt.routes.grape_auth", "ChangeEmailBody"),
    ("src.domains.mgmt.routes.grape_auth", "ChangeEmailSendCodeBody"),
    ("src.api.git_repo_api", "PRCreateBody"),
    # Issue #7088：create 显式 priority/issue_type 必须能从契约里发现，防止请求体
    # 字段再次只在实现侧存在而消费方无从填写。
    ("src.api.git_repo_api", "IssueCreateBody"),
    # 基线原有三模型（org_repos），按模块显式解析后保留，防契约漂移断言被收窄
    ("src.domains.mgmt.routes.org_repos", "BindRepoBody"),
    ("src.domains.mgmt.routes.org_repos", "BindReposBatchBody"),
    ("src.domains.mgmt.routes.org_repos", "RepoBranchBody"),
    ("src.domains.mgmt.routes.repos", "BotTokenBody"),
    ("src.domains.mgmt.routes.repos", "SceneRecommendConfigBody"),
    ("src.domains.runtime.routes.issues", "_WorkspaceRepushBody"),
    ("src.domains.runtime.routes.tasks", "TaskSelfCompleteBody"),
    ("src.domains.mgmt.routes.autopilot", "CreateTaskBody"),
    ("src.domains.mgmt.routes.im", "NotifyPrefBody"),
    ("src.domains.mgmt.admin.routes", "ResetPasswordBody"),
)


def _schema_name(path: Path, name: str) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["components"]["schemas"][name]


@pytest.mark.parametrize("copy_path", CONTRACT_COPIES, ids=lambda p: p.name)
@pytest.mark.parametrize(
    "module_path,model_name",
    REQUEST_MODELS,
    ids=[name for _, name in REQUEST_MODELS],
)
def test_request_schema_matches_implementation(copy_path, module_path, model_name):
    routes = importlib.import_module(module_path)

    model = getattr(routes, model_name)
    impl = model.model_json_schema()
    contract = _schema_name(copy_path, model_name)

    impl_fields = set(impl["properties"])
    contract_fields = set(contract["properties"])
    missing = impl_fields - contract_fields
    extra = contract_fields - impl_fields
    assert not missing, f"{copy_path.name}/{model_name} 契约缺字段：{sorted(missing)}"
    assert not extra, f"{copy_path.name}/{model_name} 契约多出实现没有的字段：{sorted(extra)}"

    assert set(contract.get("required") or []) == set(impl.get("required") or []), (
        f"{copy_path.name}/{model_name} required 不一致："
        f"contract={contract.get('required')} impl={impl.get('required')}"
    )


def test_change_email_second_factor_fields_are_contract_visible():
    for copy_path in CONTRACT_COPIES:
        props = _schema_name(copy_path, "ChangeEmailBody")["properties"]
        assert "password" in props and "old_email_code" in props, copy_path.name
        required = _schema_name(copy_path, "ChangeEmailBody").get("required") or []
        assert set(required) == {"new_email", "code"}, copy_path.name
