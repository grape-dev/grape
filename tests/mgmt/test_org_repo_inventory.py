"""Issue #5231：组织仓库清单枚举 / 补全同步（分页 / 权限 / 截断 / 幂等）。

覆盖验收标准：
- 分页枚举组织下全部可见仓库（248 级别）并幂等落库 ``grape_t_org_repo_map``；
- 权限不足 / 截断 / 命名空间未解析 / 无凭据都给结构化原因（无无原因空列表）；
- 重复同步幂等：不新增行、不清空已有分析结果；
- 存量组织补全同步（backfill）只挑缺失/过期的 ready 组织。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock

UID = 52311
ORG_SLUG = "issue5231-inv"
ORG_REPO_KEY = "gitcode:AIDevSpace/aidevspace"
NAMESPACE = "AIDevSpace"


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


def _cleanup() -> None:
    with db_lock:
        c = db.cursor()
        org_ids = [
            str(r[0])
            for r in c.execute(
                "SELECT id FROM organization WHERE owner_id=?", (UID,)
            ).fetchall()
        ]
        for org_id in org_ids:
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM managed_repos WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM grape_t_org_repo_map WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM grape_t_org_repo_sync WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organization WHERE owner_id=?", (UID,))
        db.commit()


@pytest.fixture(autouse=True)
def _fresh():
    _cleanup()
    yield
    _cleanup()


def _seed_org(slug: str = ORG_SLUG, *, org_repo_key: str = ORG_REPO_KEY,
              org_repo_owner: str = "") -> str:
    from src.domains.mgmt.user.org_db import create_org, update_org_provision_fields

    org = create_org(name=slug, slug=slug, owner_id=UID)
    assert org
    fields = {"provision_status": "ready"}
    if org_repo_key:
        fields["org_repo_key"] = org_repo_key
    if org_repo_owner:
        fields["org_repo_owner"] = org_repo_owner
    assert update_org_provision_fields(org["id"], **fields)
    return str(org["id"])


def _items(start: int, count: int) -> list[dict]:
    return [
        {"full_name": f"{NAMESPACE}/repo-{start + i}", "private": i % 3 == 0}
        for i in range(count)
    ]


class _FakeProvider:
    """按页回放的假 provider（page → items / Exception / error dict）。

    ``total`` 模拟上游返回的总数：Issue #5231 复审要求完成判定用 total 交叉
    校验（不能只看「短页即止」），钳制页大小的上游也靠它兜底。
    """

    def __init__(self, pages, total: int = 0):
        self.pages = list(pages)
        self.total = int(total or 0)
        self.calls: list[tuple] = []

    def list_namespace_repos(self, token, owner, page=1, per_page=100):
        self.calls.append((token, owner, page, per_page))
        if page - 1 >= len(self.pages):
            return {"items": [], "page": page, "per_page": per_page, "total": self.total}
        entry = self.pages[page - 1]
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, dict) and entry.get("error"):
            return entry
        return {"items": list(entry), "page": page, "per_page": per_page, "total": self.total}


def _patch(monkeypatch, provider, *, token: str = "tk_fake"):
    from src.api import deps
    from src.domains.mgmt import vcs

    monkeypatch.setattr(vcs, "create_provider", lambda name: provider)
    monkeypatch.setattr(deps, "get_user_token_for", lambda *a, **kw: token)


def _map_rows(org_id: str) -> dict:
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT repo_key, full_name, status, purpose, summary_md "
            "FROM grape_t_org_repo_map WHERE org_id=?",
            (org_id,),
        ).fetchall()
    return {str(r[0]): {"full_name": r[1], "status": r[2],
                        "purpose": r[3], "summary_md": r[4]} for r in rows}


# ---------------------------------------------------------------------------
# 分页枚举
# ---------------------------------------------------------------------------

def test_sync_pages_through_all_org_repos(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    provider = _FakeProvider([_items(0, 100), _items(100, 100), _items(200, 48)])
    _patch(monkeypatch, provider)
    monkeypatch.setenv("ORG_REPO_INVENTORY_PAGE_SIZE", "100")

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_OK, result
    assert result["fetched"] == 248
    assert result["pages"] == 3
    assert result["truncated"] is False
    assert result["merged"] == 248 and result["created"] == 248
    rows = _map_rows(org_id)
    assert len(rows) == 248
    assert "gitcode:AIDevSpace/repo-0" in rows
    assert rows["gitcode:AIDevSpace/repo-247"]["full_name"] == "AIDevSpace/repo-247"
    # 每页都带上了组织命名空间与凭据
    assert all(call[1] == NAMESPACE and call[0] == "tk_fake" for call in provider.calls)


def test_sync_reports_truncation_at_page_limit(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    provider = _FakeProvider([_items(0, 100), _items(100, 100), _items(200, 100)])
    _patch(monkeypatch, provider)
    monkeypatch.setenv("ORG_REPO_INVENTORY_PAGE_SIZE", "100")
    monkeypatch.setenv("ORG_REPO_INVENTORY_MAX_PAGES", "2")

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_TRUNCATED
    assert result["reason_code"] == inv.REASON_PAGE_LIMIT
    assert result["truncated"] is True
    assert result["fetched"] == 200
    assert result["reason"], "截断必须给出可执行原因，不能静默"
    assert len(_map_rows(org_id)) == 200


def test_upstream_clamped_page_size_still_fetches_total(monkeypatch):
    """上游钳制 per_page（返回页大小 < 请求值）时不得只取首页就报 ok。"""
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    # 请求 per_page=100，上游按自己的 20 条切片；total=250
    pages = [_items(i * 20, 20) for i in range(12)] + [_items(240, 10)]
    provider = _FakeProvider(pages, total=250)
    _patch(monkeypatch, provider)
    monkeypatch.setenv("ORG_REPO_INVENTORY_PAGE_SIZE", "100")

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_OK, result
    assert result["fetched"] == 250
    assert result["pages"] == 13, "钳制页大小时必须继续翻页直到取满 total"
    assert len(_map_rows(org_id)) == 250


def test_short_page_before_upstream_total_is_partial(monkeypatch):
    """短页但总数没取满（分页提前结束）必须标 partial + PAGE_SIZE_MISMATCH。"""
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    provider = _FakeProvider([_items(0, 20)], total=250)
    _patch(monkeypatch, provider)
    monkeypatch.setenv("ORG_REPO_INVENTORY_PAGE_SIZE", "100")

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_PARTIAL, result
    assert result["reason_code"] == inv.REASON_PAGE_SIZE_MISMATCH
    assert result["fetched"] == 20
    assert result["truncated"] is True
    assert "250" in result["reason"] and "20" in result["reason"]


def test_permission_denied_is_reported_with_reason(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError

    org_id = _seed_org()
    provider = _FakeProvider([
        UpstreamAPIError("GET", "https://gitcode.com/api/v5/orgs/X/repos", 403, "Forbidden"),
    ])
    _patch(monkeypatch, provider)

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_PERMISSION_DENIED
    assert result["reason_code"] == inv.REASON_UPSTREAM_403
    assert "权限" in result["reason"]
    assert result["fetched"] == 0
    assert _map_rows(org_id) == {}
    # 失败也要落台账（UI 才能显示原因）
    assert inv.get_sync_state(org_id)["status"] == inv.STATUS_PERMISSION_DENIED


def test_partial_result_keeps_fetched_pages_and_reports_failure(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError

    org_id = _seed_org()
    provider = _FakeProvider([
        _items(0, 100),
        UpstreamAPIError("GET", "https://gitcode.com/api/v5/orgs/X/repos", 500, "boom"),
    ])
    _patch(monkeypatch, provider)
    monkeypatch.setenv("ORG_REPO_INVENTORY_PAGE_SIZE", "100")

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_PARTIAL
    assert result["fetched"] == 100, "已拉取的部分必须保留"
    assert "已同步 100 个仓库" in result["reason"]
    assert len(_map_rows(org_id)) == 100


def test_empty_namespace_is_not_a_bare_empty_list(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    _patch(monkeypatch, _FakeProvider([[]]))

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_EMPTY
    assert result["reason_code"] == inv.REASON_ORG_NAMESPACE_EMPTY
    assert result["reason"], "「组织下确实没有仓库」也要有原因文案"


def test_missing_credential_is_structured(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    _patch(monkeypatch, _FakeProvider([[]]), token="")

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_MISSING_CREDENTIAL
    assert result["reason_code"] == inv.REASON_MISSING_CREDENTIAL
    assert result["reason"]


def test_unresolved_namespace_is_structured(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org(org_repo_key="")
    provider = _FakeProvider([[]])
    _patch(monkeypatch, provider)
    monkeypatch.setattr(
        "src.domains.mgmt.user.namespaces.list_org_namespaces", lambda *a, **kw: [])

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_NAMESPACE_UNRESOLVED
    assert result["reason_code"] == inv.REASON_ORG_NAMESPACE_UNRESOLVED
    assert provider.calls == [], "命名空间没解析出来就不能打上游"


def test_unsupported_provider_is_reported(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    _patch(monkeypatch, _FakeProvider([{"error": "unsupported_provider"}]))

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_UNSUPPORTED
    assert result["reason_code"] == inv.REASON_UNSUPPORTED_PROVIDER
    assert result["reason"]


def test_namespace_falls_back_to_org_owner_column(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org(org_repo_key="", org_repo_owner=NAMESPACE)
    provider = _FakeProvider([_items(0, 3)])
    _patch(monkeypatch, provider)

    result = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert result["status"] == inv.STATUS_OK
    assert result["namespace_owner"] == NAMESPACE
    assert provider.calls[0][1] == NAMESPACE


# ---------------------------------------------------------------------------
# 幂等
# ---------------------------------------------------------------------------

def test_repeat_sync_is_idempotent_and_preserves_analysis(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    provider = _FakeProvider([_items(0, 100), _items(100, 48)])
    _patch(monkeypatch, provider)
    first = inv.sync_org_inventory(org_id, trigger="test", force=True)
    assert first["created"] == 148

    # 模拟「该仓库已被关联并分析过」：地图行有摘要 + ready
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE grape_t_org_repo_map SET status='ready', purpose='结算服务', "
            "summary_md='# 摘要' WHERE org_id=? AND repo_key=?",
            (org_id, "gitcode:AIDevSpace/repo-5"),
        )
        db.commit()

    second = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert second["status"] == inv.STATUS_OK
    assert second["created"] == 0, "重复同步不得新增地图行"
    assert second["merged"] == 148
    rows = _map_rows(org_id)
    assert len(rows) == 148
    kept = rows["gitcode:AIDevSpace/repo-5"]
    assert kept["status"] == "ready", "重复同步不得把 ready 退回 none"
    assert kept["purpose"] == "结算服务"
    assert kept["summary_md"] == "# 摘要"


def test_fresh_state_short_circuits_upstream(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    provider = _FakeProvider([_items(0, 2)])
    _patch(monkeypatch, provider)
    inv.sync_org_inventory(org_id, trigger="test", force=True)
    calls_after_first = len(provider.calls)

    cached = inv.sync_org_inventory(org_id, trigger="test", force=False)

    assert cached["cached"] is True
    assert len(provider.calls) == calls_after_first, "TTL 内不得重复打上游"


def test_failed_resync_keeps_last_success_counters(monkeypatch):
    """一次瞬时失败不得抹掉上次成功的计数与 synced_at（复审 Optional）。"""
    from src.domains.mgmt import org_repo_inventory as inv
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError

    org_id = _seed_org()
    _patch(monkeypatch, _FakeProvider([_items(0, 100)]))
    first = inv.sync_org_inventory(org_id, trigger="test", force=True)
    assert first["fetched"] == 100 and first["synced_at"]
    first_synced_at = first["synced_at"]

    _patch(monkeypatch, _FakeProvider([
        UpstreamAPIError("GET", "https://gitcode.com/api/v5/orgs/X/repos", 403, "Forbidden"),
    ]))
    second = inv.sync_org_inventory(org_id, trigger="test", force=True)

    assert second["status"] == inv.STATUS_PERMISSION_DENIED
    assert second["fetched"] == 100, "失败不得把上次成功计数清零"
    assert second["merged"] == 100
    assert second["synced_at"] == first_synced_at, "失败不得抹掉上次成功同步时间"


def test_failed_state_backs_off_lazy_sync(monkeypatch):
    """permission_denied/partial 等状态在冷却期内不得每次打开清单都排后台同步。"""
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    inv._write_sync_state(org_id, status=inv.STATUS_PERMISSION_DENIED,
                          reason_code=inv.REASON_UPSTREAM_403, reason="403")
    scheduled: list[str] = []
    monkeypatch.setattr(inv, "schedule_inventory_sync",
                        lambda oid, **kw: scheduled.append(str(oid)))
    monkeypatch.setenv("ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS", "300")

    out = inv.maybe_sync_inventory(org_id)

    assert out["pending"] is False and out.get("backoff") is True
    assert scheduled == [], "冷却期内不得放大上游调用"

    # 冷却期归零后恢复懒触发
    monkeypatch.setenv("ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS", "0")
    out = inv.maybe_sync_inventory(org_id)

    assert out["pending"] is True
    assert scheduled == [org_id]


def test_refresh_bypasses_failure_backoff(monkeypatch):
    """?refresh=1 必须穿透失败冷却，同步重试一次。"""
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    inv._write_sync_state(org_id, status=inv.STATUS_FAILED,
                          reason_code=inv.REASON_UPSTREAM_ERROR, reason="boom")
    _patch(monkeypatch, _FakeProvider([_items(0, 3)]))
    monkeypatch.setenv("ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS", "300")

    out = inv.maybe_sync_inventory(org_id, refresh=True)

    assert out["state"]["status"] == inv.STATUS_OK
    assert out["state"]["fetched"] == 3


def test_personal_org_is_skipped(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv
    from src.domains.mgmt.user.org_db import create_org

    org = create_org(name="issue5231-personal", slug="issue5231-personal",
                     owner_id=UID, is_personal=1)
    provider = _FakeProvider([_items(0, 2)])
    _patch(monkeypatch, provider)

    result = inv.sync_org_inventory(str(org["id"]), trigger="test", force=True)

    assert result["status"] == inv.STATUS_SKIPPED
    assert provider.calls == []


# ---------------------------------------------------------------------------
# 存量补全
# ---------------------------------------------------------------------------

def test_backfill_picks_orgs_without_state(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    stale_org = _seed_org("issue5231-stale")
    fresh_org = _seed_org("issue5231-fresh")
    inv._write_sync_state(fresh_org, status=inv.STATUS_OK, fetched=1,
                          synced_at=inv._utc_now())

    scheduled: list[str] = []
    monkeypatch.setattr(inv, "schedule_inventory_sync",
                        lambda org_id, **kw: scheduled.append(str(org_id)))

    count = inv.backfill_org_inventories(limit=5, min_age_seconds=0)

    assert count >= 1
    assert stale_org in scheduled
    assert fresh_org not in scheduled, "新鲜状态的组织不该被补全重跑"


def test_inventory_summary_reflects_state(monkeypatch):
    from src.domains.mgmt import org_repo_inventory as inv

    org_id = _seed_org()
    _patch(monkeypatch, _FakeProvider([_items(0, 4)]))
    inv.sync_org_inventory(org_id, trigger="test", force=True)

    summary = inv.inventory_summary(org_id)

    assert summary["status"] == inv.STATUS_OK
    assert summary["fetched"] == 4 and summary["merged"] == 4
    assert summary["namespace"] == NAMESPACE
    assert summary["provider"] == "gitcode"
    assert summary["syncing"] is False


def test_sync_table_columns_match_schema_ddl():
    """迁移模块的列清单必须与 schema_ddl 的 DDL 同源（新库/存量库口径一致）。"""
    from src.domains.mgmt.migrations.org_repo_sync_table import REQUIRED_COLUMNS
    from src.domains.mgmt.schema_ddl import _ORG_REPO_SYNC_DDL

    for col in REQUIRED_COLUMNS:
        assert col in _ORG_REPO_SYNC_DDL, f"DDL 缺列 {col}"
    assert "CREATE TABLE IF NOT EXISTS grape_t_org_repo_sync" in _ORG_REPO_SYNC_DDL


def test_sync_table_ddl_survives_mysql_key_length():
    """台账表 DDL 必须能通过 MySQL 翻译：TEXT 主键未改写会在 MySQL 8 报 1170。

    本表曾以 ``org_id TEXT NOT NULL PRIMARY KEY`` 建表，旧 ``_COL_TEXT_PK_RE`` 只认
    ``TEXT PRIMARY KEY``，翻译层原样放行 → 迁移 202612070002 建表失败、每次启动重试。
    """
    from src.domains.mgmt.schema_ddl import _ORG_REPO_SYNC_DDL
    from src.kernel import mysql_compat as mc

    out = mc.translate_sql(_ORG_REPO_SYNC_DDL)
    org_line = next(l for l in out.splitlines() if "org_id" in l)
    assert "VARCHAR(191)" in org_line, org_line
    assert "TEXT NOT NULL PRIMARY KEY" not in out, out


def test_run_parameters_are_runtime_env_with_fallback(monkeypatch):
    """运行参数必须运行时读 env 且非法值回落：不得在 import 期硬解析。

    评审 N1 实测反例：``ORG_REPO_INVENTORY_BACKFILL_LIMIT=abc`` 曾在 import 期抛
    ValueError，使整个 mgmt 模块不可导入；且常量快照与同文件 ``_env_int`` 的
    「运行时读取、非法回落」口径相反。
    """
    import importlib

    from src.domains.mgmt import org_repo_inventory as inv

    monkeypatch.setenv("ORG_REPO_INVENTORY_BACKFILL_LIMIT", "abc")
    monkeypatch.setenv("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", "not-a-float")
    importlib.reload(inv)  # 非法值下模块必须仍可导入

    assert inv.backfill_limit() == 3
    assert inv.lock_timeout_seconds() == 1.0

    monkeypatch.setenv("ORG_REPO_INVENTORY_BACKFILL_LIMIT", "999")   # 越界钳制
    assert inv.backfill_limit() == 50

    monkeypatch.setenv("ORG_REPO_INVENTORY_BACKFILL_LIMIT", "7")     # 运行时改值即时生效
    monkeypatch.setenv("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", "2.5")
    assert inv.backfill_limit() == 7
    assert inv.lock_timeout_seconds() == 2.5

    # CS3-08：nan/inf 是 float() 能解析但语义非法的值。nan 会让
    # threading.Lock.acquire(timeout=nan) 抛 ValueError；inf 也不是可用的
    # 等待时长。统一按「非法值回落默认」，不做钳制藏值。
    monkeypatch.setenv("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", "nan")
    assert inv.lock_timeout_seconds() == 1.0
    monkeypatch.setenv("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", "inf")
    assert inv.lock_timeout_seconds() == 1.0
    monkeypatch.setenv("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", "-inf")
    assert inv.lock_timeout_seconds() == 1.0


def test_provision_sync_delay_falls_back_on_invalid_env(monkeypatch):
    """org_provision 的同步延迟同样运行时读取、非法值回落（评审 N1 同族）。"""
    from src.domains.mgmt import org_provision

    monkeypatch.setenv("ORG_PROVISION_INVENTORY_SYNC_DELAY_SECONDS", "oops")
    assert org_provision._inventory_sync_delay_seconds() == 2.0
    monkeypatch.setenv("ORG_PROVISION_INVENTORY_SYNC_DELAY_SECONDS", "nan")
    assert org_provision._inventory_sync_delay_seconds() == 2.0
    monkeypatch.setenv("ORG_PROVISION_INVENTORY_SYNC_DELAY_SECONDS", "0.5")
    assert org_provision._inventory_sync_delay_seconds() == 0.5
