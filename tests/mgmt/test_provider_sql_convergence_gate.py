"""静态闸：Provider / 凭据直拼 SQL 只允许存在于 mgmt 的 repository 模块。

背景（P1-4 单一事实源 + 本轮收敛）：Provider 的两张表
``grape_t_sandbox_provider_config`` / ``grape_t_sandbox_provider_workers`` 与运行域
``runtime_credentials`` 的读写在 ``src/domains/mgmt/provider_credential_ref.py`` 收口，
``admin/sandbox_providers.py`` 与 ``routes/settings.py`` 只允许调用具名函数。

本闸锁死两条口径：
  1. 两个调用方模块不得出现 ``FROM grape_t_sandbox_provider...`` /
     ``FROM runtime_credentials``（含 DELETE FROM —— 删除也是数据访问）；
  2. 仓库模块必须是中立层（不 import admin / routes），且调用方确实经它取数
     （防止「删掉 SQL 顺手把功能删了」的空转式通过）。

``FROM grape_t_sandbox_templates ... LEFT JOIN grape_t_sandbox_provider_config`` 这类
模板结果集查询不在本闸范围：FROM 主体是模板表，Provider 只作为 enabled 过滤谓词，
分页/搜索仍在路由内组装（搬进仓库反而复制一套分页语义）。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

REPOSITORY = "src/domains/mgmt/provider_credential_ref.py"

CALLERS = (
    "src/domains/mgmt/admin/sandbox_providers.py",
    "src/domains/mgmt/routes/settings.py",
)

FORBIDDEN_SQL = (
    re.compile(r"\bFROM\s+grape_t_sandbox_provider", re.IGNORECASE),
    re.compile(r"\bFROM\s+runtime_credentials\b", re.IGNORECASE),
)


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_callers_have_no_direct_provider_or_credential_sql():
    """两个调用方模块零直拼 Provider/凭据 SQL（含 DELETE FROM）。"""
    problems = []
    for rel in CALLERS:
        for lineno, line in enumerate(_read(rel).splitlines(), 1):
            for pattern in FORBIDDEN_SQL:
                if pattern.search(line):
                    problems.append(f"{rel}:{lineno}: {line.strip()}")
    assert not problems, "直拼 SQL 残留（请收敛到 provider_credential_ref）：\n" + "\n".join(problems)


def test_repository_owns_the_provider_sql_and_stays_neutral():
    """SQL 只出现在仓库模块；仓库不得反向 import 调用方。"""
    text = _read(REPOSITORY)
    assert "FROM grape_t_sandbox_provider_config" in text
    assert "FROM grape_t_sandbox_provider_workers" in text
    assert "INSERT INTO grape_t_sandbox_provider_config" in text
    assert "UPDATE grape_t_sandbox_provider_config" in text
    assert "DELETE FROM grape_t_sandbox_provider_config" in text
    assert "mgmt.admin" not in text
    assert "mgmt.routes" not in text
    assert "global_workers" not in text


def test_callers_actually_use_the_repository():
    """调用方必须通过仓库具名函数取数（不是把 SQL 删掉了事）。"""
    for rel in CALLERS:
        text = _read(rel)
        calls = re.findall(r"_provider_repo\.([a-z_]+)\(", text)
        assert calls, f"{rel} 未调用 provider repository"
        # 解析器仍是唯一凭据口径（历史入口保持不变）。
        assert "provider_credential_ref" in text
    admin_calls = set(re.findall(
        r"_provider_repo\.([a-z_]+)\(",
        _read("src/domains/mgmt/admin/sandbox_providers.py")))
    assert {"provider_row", "provider_inventory_rows", "provider_worker_rows_bulk",
            "insert_provider_config", "update_provider_config",
            "delete_provider_config"} <= admin_calls