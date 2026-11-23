"""Issue #3994：skills list 仓库定位参数口径统一（契约/文档断言）。

方案（Spec 选项 2）：服务端 OpenAPI 端点 summary/description 与帮助文档统一
`--repo "owner/repo"` 口径，不新增 `--owner`；`$REPO_FULL_NAME` 为无 provider
前缀形式，另接受可选的 `gitcode:`/`github:` 前缀；列表端点按 repo 过滤并按
调用方身份鉴权，不做 owner 派生。本测试锁定契约与文档不回退。
"""
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app

client = TestClient(app)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_DOC = _REPO_ROOT / "help" / "api" / "05-skills.md"
_CLI_DOC = _REPO_ROOT / "help" / "usage" / "cli.md"


def _skills_list_get_op() -> dict:
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    return resp.json()["paths"]["/api/skills"]["get"]


def _skills_list_doc_section() -> str:
    text = _SKILLS_DOC.read_text(encoding="utf-8")
    start = text.index("## GET /api/skills —")
    nxt = text.find("\n## ", start + 1)
    return text[start:] if nxt == -1 else text[start:nxt]


def test_skills_list_summary_declares_repo_scope_at_cli_help_top():
    """CLI 帮助首行来自端点 summary——必须在此声明仓库定位口径与无独立 --owner。"""
    summary = _skills_list_get_op().get("summary", "")
    assert "owner/repo" in summary, f"端点 summary 缺 owner/repo 口径: {summary!r}"
    assert "REPO_FULL_NAME" in summary, f"端点 summary 未映射 $REPO_FULL_NAME: {summary!r}"
    assert "no separate --owner" in summary.lower(), \
        f"端点 summary 未声明无独立 --owner: {summary!r}"
    assert "owner is part of repo" in summary.lower(), \
        f"端点 summary 未在顶部给出无独立 --owner 的原因: {summary!r}"


def test_skills_list_endpoint_description_declares_repo_scope():
    """端点 description 说明取值形式、前缀边界与无独立 --owner 的原因。"""
    description = _skills_list_get_op().get("description", "")
    assert "owner/repo" in description, f"端点 description 缺 owner/repo 口径: {description!r}"
    assert "REPO_FULL_NAME" in description, \
        f"端点 description 未映射 $REPO_FULL_NAME: {description!r}"
    assert "no separate --owner" in description.lower(), \
        f"端点 description 未声明无独立 --owner: {description!r}"
    assert "provider prefix" in description.lower(), \
        f"端点 description 未说明可选 provider 前缀与无前缀形式的边界: {description!r}"


def test_skills_list_repo_query_description_declares_repo_scope():
    """repo 查询参数 description 补 owner/repo 取值与无独立 --owner，保留 #1790 格式说明。"""
    op = _skills_list_get_op()
    repo_param = next(p for p in op["parameters"] if p["name"] == "repo")
    description = repo_param.get("description", "")
    assert "owner/repo" in description, f"repo 参数缺 owner/repo 口径: {description!r}"
    assert "REPO_FULL_NAME" in description, f"repo 参数未映射 $REPO_FULL_NAME: {description!r}"
    assert "无独立 `--owner`" in description, \
        f"repo 参数未声明无独立 --owner: {description!r}"
    assert "1790" in description, f"repo 参数丢失 #1790 格式校验说明: {description!r}"


def test_help_api_skills_doc_declares_repo_scope():
    """help/api/05-skills.md 的 GET /api/skills repo 行补 owner/repo + $REPO_FULL_NAME 口径。"""
    section = _skills_list_doc_section()
    assert "owner/repo" in section, "05-skills.md 技能列表段缺 owner/repo 口径"
    assert "REPO_FULL_NAME" in section, "05-skills.md 技能列表段缺 $REPO_FULL_NAME 映射"
    assert "无独立 `--owner`" in section, "05-skills.md 技能列表段未声明无独立 --owner"


def test_help_usage_cli_doc_has_skills_list_repo_full_name_example():
    """help/usage/cli.md 含 grape skills list --repo "$REPO_FULL_NAME" 标准示例与变量映射。"""
    text = _CLI_DOC.read_text(encoding="utf-8")
    assert 'grape skills list --repo "$REPO_FULL_NAME"' in text, \
        'cli.md 缺 `grape skills list --repo "$REPO_FULL_NAME"` 标准示例'
    assert "REPO_OWNER" in text, "cli.md 未列出 REPO_OWNER 变量映射"
    assert "REPO_NAME" in text, "cli.md 未列出 REPO_NAME 变量映射"
    assert "无独立 `--owner`" in text, "cli.md 未声明无独立 --owner"