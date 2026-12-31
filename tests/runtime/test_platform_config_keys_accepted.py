import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


def test_platform_configs_are_accepted_by_the_importer():
    from sqlalchemy.orm import Session
    from src.kernel.persistence.engine import get_engine
    from src.domains.platform import importer

    with Session(get_engine()) as s:
        report = importer.scan_and_apply(s, apply=False)
    assert report.failed == [], (
        "平台配置被整条拒绝（该平台会 orphaned/enabled=0，用户面仓库列表整页为空）："
        + "; ".join(report.failed)
    )
    assert {"gitcode", "github"} <= set(report.platforms and [c.provider for c in report.platforms])


def test_channel_login_capability_keys_are_tolerated_by_importer():
    from sqlalchemy.orm import Session
    from src.kernel.persistence.engine import get_engine
    from src.domains.platform import importer

    fields, errors = importer.load_oauth_channels()
    assert not errors, f"渠道卡解析失败: {errors}"
    assert fields["gitcode"].get("existence_url")
    assert fields["gitee"].get("org_existence_url")

    with Session(get_engine()) as s:
        report = importer.scan_and_apply(s, apply=False)
    channel_failures = [f for f in report.failed if f.startswith("channel:")]
    assert channel_failures == [], (
        "渠道卡登录能力位被导入器整条拒绝（该渠道会 orphaned/enabled=0）："
        + "; ".join(channel_failures)
    )
    assert {"gitcode", "github", "gitee"} <= {c.provider for c in report.channels}


@pytest.mark.parametrize(
    "column",
    ["create_repo_options", "branch_create_form", "issue_write_form", "issue_search",
     "pr_comment_endpoint", "pr_labels_via_issues", "workflows_write", "webhook_dialect",
     "webhook_secret_mode", "webhook_path_b"],
)
def test_card_capability_flags_are_persisted_columns(column):
    from src.kernel.persistence.models_platform_object import RepoPlatformModel

    cols = {c.name for c in RepoPlatformModel.__table__.columns}
    assert column in cols, f"卡能力位 {column} 未落表（importer 会整条拒绝平台配置）"


def test_gitcode_webhook_secret_mode_defaults_when_config_omits_it():
    from src.domains.runtime.vcs.platform_card import build_platform_card

    card = build_platform_card("gitcode", {
        "dialect": "github", "host": "gitcode.com", "webhook_dialect": "gitee_v5",
    })
    assert card.webhook_secret_mode == "random_secret"
    assert card.webhook_path_b is True

_CARD_SRC = os.path.join(ROOT, "src", "domains", "runtime", "vcs", "platform_card.py")
_MGMT_SRC = os.path.join(ROOT, "src", "domains", "mgmt", "public", "__init__.py")
_RAW_ALIAS = {"owner_identity_token_fallback": "owner_fallback"}


def _raw_read_keys() -> set:
    import re

    src = open(_CARD_SRC, encoding="utf-8").read()
    body = src[src.index("def build_platform_card("):]
    return set(re.findall(r'raw\.get\(\s*"([a-z0-9_]+)"', body))


def _allowlists() -> tuple:
    import re

    out = []
    for path in (_CARD_SRC, _MGMT_SRC):
        src = open(path, encoding="utf-8").read()
        block = re.search(r"_PLATFORM_CARD_COLUMNS = \(([^)]*)\)", src, re.S).group(1)
        out.append({c.strip().strip('"\'') for c in block.split(",") if c.strip()})
    return tuple(out)


def _cross_domain_selects() -> tuple:
    import re

    src = open(_MGMT_SRC, encoding="utf-8").read()
    one = re.search(r'"repo_platform_cards": \((.*?)\),\n', src, re.S).group(1)
    every = re.search(r'"repo_platform_cards_all": \((.*?)\),\n', src, re.S).group(1)
    return one, every


def test_card_capabilities_reach_the_table_read_path():
    from src.kernel.persistence.models_platform_object import RepoPlatformModel

    cols = {c.name for c in RepoPlatformModel.__table__.columns}
    required = {_RAW_ALIAS.get(k, k) for k in _raw_read_keys()} & cols
    runtime_cols, mgmt_cols = _allowlists()
    one, every = _cross_domain_selects()

    problems = []
    for col in sorted(required):
        if col not in runtime_cols:
            problems.append(f"runtime._PLATFORM_CARD_COLUMNS 缺 {col}")
        if col not in mgmt_cols:
            problems.append(f"mgmt._PLATFORM_CARD_COLUMNS 缺 {col}")
        if col not in one:
            problems.append(f"repo_platform_cards SELECT 缺 {col}")
        if col not in every:
            problems.append(f"repo_platform_cards_all SELECT 缺 {col}")
    assert not problems, "卡能力位未贯通表读链路：\n  " + "\n  ".join(problems)


def test_allowlists_stay_in_sync():
    runtime_cols, mgmt_cols = _allowlists()
    assert runtime_cols == mgmt_cols, (
        f"两份白名单不一致：runtime-only={sorted(runtime_cols - mgmt_cols)} "
        f"mgmt-only={sorted(mgmt_cols - runtime_cols)}")

def test_every_platform_config_builds_a_card_from_table_truth():
    from src.domains.platform import importer
    from src.domains.runtime.vcs.platform_card import build_platform_card

    fields_by_provider, errors = importer.load_repo_platforms()
    assert not errors, f"平台配置解析有错: {errors}"
    assert set(fields_by_provider) >= {"gitcode", "github", "gitlab", "gitee"}, (
        f"四个平台卡都必须在场（G3）：{sorted(fields_by_provider)}")

    from src.kernel.persistence.models_platform_object import RepoPlatformModel

    model_defaults = {}
    for col in RepoPlatformModel.__table__.columns:
        default = getattr(col.default, "arg", "") if col.default is not None else ""
        model_defaults[col.name] = "" if default is None else default

    problems = []
    for provider, fields in sorted(fields_by_provider.items()):
        row = dict(model_defaults)
        row.update(fields)
        row["provider"] = provider
        try:
            card = build_platform_card(provider, row)
        except Exception as e:
            problems.append(f"{provider}: {e}")
            continue
        if not getattr(card, "branch_create_form", ""):
            problems.append(f"{provider}: branch_create_form 为空")
        if not getattr(card, "issue_write_form", ""):
            problems.append(f"{provider}: issue_write_form 为空")
    assert not problems, "平台配置缺键，表真源卡构建会失败：\n  " + "\n  ".join(problems)

_DDL_SRC = os.path.join(ROOT, "src", "api", "platform_object_ddl.py")
_DDL_DOC = os.path.join(ROOT, "docs", "weekly-09", "multi-platform-decouple", "d109-schema.sql")


def _ddl_text(path: str) -> str:
    import ast
    import re

    raw = open(path, encoding="utf-8").read()
    if raw[:1] != "C" and "CREATE TABLE IF NOT EXISTS grape_t_repo_platforms" not in raw:
        tree = ast.parse(raw)
        raw = "\n".join(n.value for n in ast.walk(tree)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str))
    m = re.search(r"CREATE TABLE IF NOT EXISTS grape_t_repo_platforms\b(.*?)\);", raw, re.S)
    assert m, f"{path} 未找到 grape_t_repo_platforms 建表块"
    return m.group(0)


def _ddl_columns(path: str) -> set:
    body = _ddl_text(path)
    cols = set()
    for line in body.splitlines():
        s = line.strip()
        head = s.upper().split()[0] if s.split() else ""
        if not s or s.startswith("--") or head in {"CREATE", "PRIMARY", "UNIQUE", "FOREIGN",
                                                  "KEY", "CONSTRAINT", "INDEX"} or s.startswith(")"):
            continue
        name = s.split()[0].strip('`"')
        if name:
            cols.add(name)
    return cols


def test_create_table_ddl_covers_every_model_column():
    from src.kernel.persistence.models_platform_object import RepoPlatformModel

    model_cols = {c.name for c in RepoPlatformModel.__table__.columns}
    api_cols = _ddl_columns(_DDL_SRC)
    doc_cols = _ddl_columns(_DDL_DOC)
    problems = []
    missing_api = sorted(model_cols - api_cols)
    missing_doc = sorted(model_cols - doc_cols)
    if missing_api:
        problems.append(f"platform_object_ddl.py 缺列: {missing_api}")
    if missing_doc:
        problems.append(f"d109-schema.sql 缺列: {missing_doc}")
    if api_cols != doc_cols:
        problems.append(
            f"两处 DDL 不一致：仅 api={sorted(api_cols - doc_cols)} 仅 doc={sorted(doc_cols - api_cols)}")
    assert not problems, "建表 DDL 与模型列漂移：\n  " + "\n  ".join(problems)
