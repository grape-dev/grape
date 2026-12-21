"""Issue #6125：webhook 事件归属丢号（miss 台账 + 认领回填 + bot actor + 指标/告警）。

覆盖验收项：
1. 两跳全 miss → 「待认领台账」留行（provider/login/repo/次数/首末次）；
2. 负缓存 TTL 生效 —— 同 login 二次 miss 不再读库、不再累计台账；
3. 该登录名后续解析成功 → 认领台账并回填历史 `issue.user_id`；
4. bot actor（仓库 bot 名单命中）→ 归属命中，不再落 0；
5. `grape_user_attribution_total{outcome,provider,repo}` 有计数且 label 不含 username；
6. um 两跳读不在 db_lock 内（结构断言 + 行为断言）；
7. 回填分页上限（≤limit/批）由 runtime public 原语执行。
"""
import inspect
import json

import pytest

from src.kernel.session_manager import db, db_lock

UID_HIT = "6125"
UID_BOT = "6126"
LOGIN = "issue6125_user"
BOT_LOGIN = "gcw_6125_bot"
REPO = "gitcode:acme/attr6125"
REPO_NAME = "acme/attr6125"


def _cleanup():
    with db_lock:
        c = db.cursor()
        for uid in (UID_HIT, UID_BOT):
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            c.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (uid,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM grape_t_user_attribution_pending "
                  "WHERE platform_login IN (?, ?)", (LOGIN, BOT_LOGIN))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    from src.domains.runtime.issues_center import clear_attribution_cache

    clear_attribution_cache()
    yield
    _cleanup()
    clear_attribution_cache()


def _seed_account(uid: str, username: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_accounts (id, username, email, status) "
            "VALUES (?, ?, ?, 1)", (uid, username, f"{username}@t.local"))
        db.commit()


def _seed_identity(uid: str, provider: str, login: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, status) "
            "VALUES (?, ?, ?, ?, 1)", (uid, provider, f"ext-{uid}", login))
        db.commit()


def _seed_repo_bot(repo_key: str, bot_login: str):
    owner, name = REPO_NAME.split("/")
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, bot_username) "
            "VALUES (?, ?, ?, ?, ?)", (repo_key, owner, name, REPO_NAME, bot_login))
        db.commit()


def _seed_issue_row(user_id: str, assignee: str, repo_key: str = REPO,
                    issue_number: int = 6125, created_by: str = "") -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "status, created_by) VALUES (?, ?, ?, ?, 'attr', 'active', ?)",
            (user_id, assignee, repo_key, issue_number, created_by))
        db.commit()
        return int(c.lastrowid)


def _pending_rows(login: str, provider: str = "gitcode") -> list[dict]:
    from src.domains.mgmt.public import list_attribution_pending

    return [r for r in list_attribution_pending(provider, 100)
            if r["platform_login"] == login and r["provider"] == provider]


def _issue_user_id(issue_id: int) -> str:
    row = db.cursor().execute("SELECT user_id FROM issue WHERE id=?", (issue_id,)).fetchone()
    return str(row[0]) if row else ""


# ---------------------------------------------------------------- 1/2. miss → 台账 + 负缓存


def test_miss_records_pending_ledger_and_negative_cache_skips_db(caplog):
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    with caplog.at_level("WARNING"):
        assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None

    rows = _pending_rows(LOGIN)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["repo_key"] == REPO
    assert row["miss_count"] == 1
    assert row["first_seen_at"] and row["last_seen_at"], row
    assert row["claimed_user_id"] == ""
    # 既有可追溯性保留（Issue #178 的 WARNING 文案仍在，只是补上台账信息）
    assert any("unified_user_mapping" in r.message for r in caplog.records)

    # 负缓存：同 (provider, login) 二次 miss 不再读库、不再累计台账
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("src.domains.mgmt.public.mapping_user_id_preferring_account",
                   lambda *a, **kw: pytest.fail("negative cache hit must not read um"))
        mp.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login",
                   lambda *a, **kw: pytest.fail("negative cache hit must not read identity"))
        assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    assert _pending_rows(LOGIN)[0]["miss_count"] == 1


def test_miss_accumulates_per_repo_for_distinct_rows():
    from src.domains.runtime.issues_center import (
        _get_user_id_by_gitcode,
        clear_attribution_cache,
    )

    other = "gitcode:acme/attr6125-other"
    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    clear_attribution_cache()
    assert _get_user_id_by_gitcode(LOGIN, repo_key=other) is None
    rows = _pending_rows(LOGIN)
    assert sorted(r["repo_key"] for r in rows) == sorted([REPO, other]), rows
    # 同一仓再 miss 一次 → 累计（而不是新增一行）
    clear_attribution_cache()
    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    by_repo = {r["repo_key"]: r for r in _pending_rows(LOGIN)}
    assert by_repo[REPO]["miss_count"] == 2
    assert by_repo[other]["miss_count"] == 1


# ---------------------------------------------------------------- 3. 认领 + 回填


def test_login_after_miss_claims_ledger_and_backfills_history():
    from src.domains.runtime.issues_center import (
        _get_user_id_by_gitcode,
        clear_attribution_cache,
    )

    issue_id = _seed_issue_row(user_id="0", assignee=LOGIN)
    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    assert _issue_user_id(issue_id) == "0"

    # 该登录名完成绑定（身份域出现权威行）→ 下一次解析命中并回填历史
    _seed_account(UID_HIT, "issue6125_user_reg")
    _seed_identity(UID_HIT, "gitcode", LOGIN)
    clear_attribution_cache()
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=REPO)) == UID_HIT

    assert _issue_user_id(issue_id) == UID_HIT
    row = _pending_rows(LOGIN)[0]
    assert row["claimed_user_id"] == UID_HIT
    assert row["claimed_at"]
    assert row["backfilled_count"] >= 1


def test_backfill_never_overwrites_existing_owner():
    from src.domains.runtime.public import backfill_issue_user_id_by_login

    kept = _seed_issue_row(user_id="777", assignee=LOGIN)
    empty = _seed_issue_row(user_id="0", assignee=LOGIN, issue_number=6126)
    assert backfill_issue_user_id_by_login(REPO, LOGIN, UID_HIT) == 1
    assert _issue_user_id(kept) == "777"
    assert _issue_user_id(empty) == UID_HIT


def test_backfill_respects_batch_limit():
    from src.domains.runtime.public import backfill_issue_user_id_by_login

    ids = [_seed_issue_row(user_id="0", assignee=LOGIN, issue_number=7000 + i)
           for i in range(3)]
    # 单页 2 行 + 只允许 1 页 → 只回填 2 行（分页上限生效，不会一次扫全仓）
    assert backfill_issue_user_id_by_login(REPO, LOGIN, UID_HIT, limit=2, max_pages=1) == 2
    assert sum(1 for i in ids if _issue_user_id(i) == UID_HIT) == 2


# ---------------------------------------------------------------- 4. bot actor


def test_bot_actor_hits_repo_bot_account(caplog):
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_repo_bot(REPO, BOT_LOGIN)
    _seed_account(UID_BOT, BOT_LOGIN)  # bot 是 grape 账号，但没有任何 identity/um 行
    assert str(_get_user_id_by_gitcode(BOT_LOGIN, repo_key=REPO)) == UID_BOT
    assert _pending_rows(BOT_LOGIN) == [], "bot 命中不应落待认领台账"


def test_bot_actor_uses_platform_bot_names_without_hardcoding(monkeypatch):
    """平台 bot 行（get_global_bot_usernames_for）命中同样走 bot_hit。"""
    from src.domains.runtime import issues_center

    platform_bot = "gcw_platform_bot_6125"
    _seed_account(UID_BOT, platform_bot)
    monkeypatch.setattr("src.domains.mgmt.public.repo_bot_username_any", lambda rk: "")
    monkeypatch.setattr("src.domains.mgmt.public.get_global_bot_usernames_for",
                        lambda provider: [platform_bot])
    assert str(issues_center._get_user_id_by_gitcode(platform_bot, repo_key=REPO)) == UID_BOT
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (UID_BOT,))
        db.commit()


def test_bot_name_without_account_still_records_miss():
    """名单命中但 bot 账号不存在 → 仍按 miss 记账（不静默漏号）。"""
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_repo_bot(REPO, BOT_LOGIN)
    assert _get_user_id_by_gitcode(BOT_LOGIN, repo_key=REPO) is None
    assert len(_pending_rows(BOT_LOGIN)) == 1


# ---------------------------------------------------------------- 5. 指标


def test_metric_labels_are_bounded_and_carry_no_username():
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight.observability import registry
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    assert _get_user_id_by_gitcode(LOGIN, repo_key=REPO) is None
    body = generate_latest(registry).decode()
    assert "grape_user_attribution_total" in body
    line = next(ln for ln in body.splitlines()
                if ln.startswith("grape_user_attribution_total{")
                and 'outcome="miss"' in ln and 'provider="gitcode"' in ln
                and 'repo="gitcode:acme/attr6125"' in ln)
    assert LOGIN not in body, "用户名不得进入指标 label（无界基数）"
    assert "username" not in line
    assert "pending_claim" in _OUTCOMES_OF_MODULE()


def _OUTCOMES_OF_MODULE():
    from src.kernel import user_attribution_metrics as m

    return m.OUTCOMES


# ---------------------------------------------------------------- 6. 锁外读


def test_um_lookup_runs_outside_db_lock(monkeypatch):
    """um 两跳读必须在 db_lock 之外（结构断言 + 行为断言）。"""
    from src.domains.runtime import issues_center

    src_text = inspect.getsource(issues_center._get_user_id_by_gitcode)
    assert "with db_lock" not in src_text, "归因读路径不得再持 db_lock"

    class _ProbeLock:
        depth = 0

        def __enter__(self):
            _ProbeLock.depth += 1
            return self

        def __exit__(self, *exc):
            _ProbeLock.depth -= 1
            return False

    seen = {}

    def _fake_preferring(column, value):
        seen["depth"] = _ProbeLock.depth
        return UID_HIT

    monkeypatch.setattr(issues_center, "db_lock", _ProbeLock())
    monkeypatch.setattr("src.domains.mgmt.public.mapping_user_id_preferring_account",
                        _fake_preferring)
    monkeypatch.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login",
                        lambda provider, login: 0)
    assert str(issues_center._get_user_id_by_gitcode(LOGIN, repo_key=REPO)) == UID_HIT
    assert seen["depth"] == 0, "um 查询仍在 db_lock 临界区内执行"


def test_positive_cache_short_circuits_db(monkeypatch):
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode

    _seed_account(UID_HIT, "issue6125_user_reg")
    _seed_identity(UID_HIT, "gitcode", LOGIN)
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=REPO)) == UID_HIT

    def _boom(*a, **kw):
        raise AssertionError("positive cache hit must not re-resolve")

    monkeypatch.setattr("src.domains.mgmt.public.resolve_user_id_by_platform_login", _boom)
    assert str(_get_user_id_by_gitcode(LOGIN, repo_key=REPO)) == UID_HIT


# ---------------------------------------------------------------- 台账可见面


def test_ledger_rows_are_json_friendly():
    from src.domains.mgmt.public import (
        claim_pending_by_login,
        list_attribution_pending,
        upsert_attribution_pending,
    )

    upsert_attribution_pending("gitcode", LOGIN, REPO)
    rows = list_attribution_pending("gitcode", 10)
    row = next(r for r in rows if r["platform_login"] == LOGIN)
    assert json.dumps(row)  # 只返回 JSON 友好类型
    assert set(row) == {"provider", "platform_login", "repo_key", "miss_count",
                        "first_seen_at", "last_seen_at", "claimed_user_id",
                        "claimed_at", "backfilled_count"}
    assert claim_pending_by_login("gitcode", LOGIN, UID_HIT) == 1
    assert _pending_rows(LOGIN)[0]["claimed_user_id"] == UID_HIT
    # 已认领行不再出现在「待认领」候选里（防重复回填）
    from src.domains.mgmt.user.attribution_pending import unclaimed_rows

    assert unclaimed_rows("gitcode", LOGIN) == []