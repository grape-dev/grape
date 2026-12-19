"""契约副本 vs 实现模型的请求 schema 守卫（架构守护 C-2 的盲区补齐）。

背景：`scripts/check-openapi-endpoints.py` 只比对 paths/operationId/基线子集，
`test_write_openapi_contract_no_shrink` 只拦收缩——**请求字段增删两边都拦不住**。
#3469 就栽在这：`ChangeEmailBody` 实现加了可选 `password`/`old_email_code`，
两份契约副本仍只有 `new_email`/`code`，消费方按契约生成客户端必然吃 400
`NEED_SECOND_FACTOR` 且无从发现补参方式。

checklist（新增/修改请求体字段时）：① 改实现模型；②
`python3 scripts/regenerate_openapi.py` 再生落地副本（基线副本按需同步对应
schema 节点）；③ 把模型补进下方 `REQUEST_MODELS`，让两份副本同时被锁。
#6174 复审：`BotTokenBody` 的 `bot_token` 改可空并新增 `requires_workflow_write`
即按此三步补锁——否则契约仍宣告默认 `""`，调用方按契约填值会命中清除分支。
"""
import importlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT_COPIES = (
    ROOT / "help" / "api" / "openapi-baseline.json",
    ROOT / "src" / "api" / "frontend" / "shell" / "openapi.json",
)
# (module path, model name)：实现模型所在的模块不一定在 grape_auth（#4419 的
# PRCreateBody 在 src/api/git_repo_api.py），按模型显式指定模块，避免盲 getattr。
REQUEST_MODELS = (
    ("src.domains.mgmt.routes.grape_auth", "ChangeEmailBody"),
    ("src.domains.mgmt.routes.grape_auth", "ChangeEmailSendCodeBody"),
    ("src.api.git_repo_api", "PRCreateBody"),
    # 基线原有三模型（org_repos），按模块显式解析后保留，防契约漂移断言被收窄
    ("src.domains.mgmt.routes.org_repos", "BindRepoBody"),
    ("src.domains.mgmt.routes.org_repos", "BindReposBatchBody"),
    ("src.domains.mgmt.routes.org_repos", "RepoBranchBody"),
    # #6174 复审：BotTokenBody 的 `bot_token` 改可空并新增 `requires_workflow_write`，
    # 两份契约副本必须同步再生——否则按契约填 `bot_token=""` 的调用会命中清除分支。
    ("src.domains.mgmt.routes.repos", "BotTokenBody"),
    # Issue #6778：workspace repush 请求体新增 `dry_run` 并收窄 `branch` 描述，两份契约
    # 副本必须同步再生——否则按契约生成的客户端不知道有 dry_run 预览能力。
    ("src.domains.runtime.routes.issues", "_WorkspaceRepushBody"),
    # Issue #6926：qa 完成回执新增可选 `verdict`，写入 structured_output 供门禁取权威值。
    # 契约副本漏该字段会让调用方按契约生成客户端时无法回传结构化 verdict。
    ("src.domains.runtime.routes.tasks", "TaskSelfCompleteBody"),
    # Issue #7395：`CreateTaskBody.repo_key` 由可选转必填，两份契约副本必须同步再生——
    # 否则按契约生成客户端会漏传 `repo_key` 而吃 422。
    ("src.domains.mgmt.routes.autopilot", "CreateTaskBody"),
    # PR #4329：轮换任务 limit 语义更新为 0=服务端上限 200，契约副本必须同步锁住。
    ("src.domains.mgmt.admin.routes", "RotateWebhookSecretsBody"),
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

    # 必填口径必须一致（可选项不得在契约里被标成 required，反之亦然）
    assert set(contract.get("required") or []) == set(impl.get("required") or []), (
        f"{copy_path.name}/{model_name} required 不一致："
        f"contract={contract.get('required')} impl={impl.get('required')}"
    )


def test_change_email_second_factor_fields_are_contract_visible():
    """#3469 的二次因子字段必须能从契约里发现（C-2 的回归锁）。"""
    for copy_path in CONTRACT_COPIES:
        props = _schema_name(copy_path, "ChangeEmailBody")["properties"]
        assert "password" in props and "old_email_code" in props, copy_path.name
        required = _schema_name(copy_path, "ChangeEmailBody").get("required") or []
        assert set(required) == {"new_email", "code"}, copy_path.name

def test_rotate_webhook_body_limit_description_matches_impl():
    """CS8-05: limit 语义变更（0=服务端上限 200）必须同步到两份契约副本。"""
    import importlib
    mod = importlib.import_module("src.domains.mgmt.admin.routes")
    impl = mod.RotateWebhookSecretsBody.model_json_schema()
    for copy_path in CONTRACT_COPIES:
        contract = _schema_name(copy_path, "RotateWebhookSecretsBody")
        assert (contract["properties"]["limit"].get("description")
                == impl["properties"]["limit"].get("description")), copy_path.name
