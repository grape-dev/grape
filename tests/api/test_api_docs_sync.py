from pathlib import Path

from src.kernel.help_docs_sync import compare, is_exempt, load_contract_ops, load_doc_ops

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HELP_DIR = _REPO_ROOT / "help" / "api"

ALL_DOCS = [
    "00-auth.md", "01-tasks.md", "02-repos.md", "03-agents.md", "04-chat.md",
    "05-skills.md", "06-scenes.md", "07-knowledge.md", "08-events.md",
    "09-task-logs.md", "10-git-repos.md", "11-issues.md", "12-a2a.md",
    "13-settings.md", "14-runtime.md", "15-devstage.md", "16-auth-and-misc.md",
    "17-feedback.md", "18-patrol.md",
    "20-context.md",
    "README.md",
]


def test_every_contract_op_is_documented():
    contract = load_contract_ops()
    docs = load_doc_ops()
    missing = sorted(
        (m, p, op_id)
        for (m, p), op_id in contract.items()
        if (m, p) not in docs and not is_exempt(m, p)
    )
    assert not missing, "\n".join(
        f"契约有、文档缺: {m.upper()} {p} ({op_id})" for m, p, op_id in missing)


def test_every_documented_op_is_in_contract():
    contract = load_contract_ops()
    docs = load_doc_ops()
    extra = sorted((m, p) for m, p in docs
                   if (m, p) not in contract and not is_exempt(m, p))
    assert not extra, "\n".join(
        f"文档有、契约无（疑似已下线）: {m.upper()} {p}" for m, p in extra)


def test_compare_helper_consistent():
    missing, extra = compare()
    assert isinstance(missing, list) and isinstance(extra, list)


def test_readme_links_all_doc_files():
    readme = (_HELP_DIR / "README.md").read_text(encoding="utf-8")
    for doc in ALL_DOCS:
        if doc == "README.md":
            continue
        assert doc in readme, f"README 缺少链接: {doc}"
        assert (_HELP_DIR / doc).exists(), f"缺失文档: {doc}"

def test_org_endpoints_documented():
    missing, extra = compare()
    org_missing = [x for x in missing if x[1].startswith("/api/orgs")]
    org_extra = [x for x in extra if x[1].startswith("/api/orgs")]
    assert not org_missing, f"组织接口缺文档: {org_missing}"
    assert not org_extra, f"组织文档有契约外端点: {org_extra}"
