"""Issue #7632 验收 2：探活把 webhook_id=0 的存量行纳入巡检（自愈回填）。

此前 `if not expected_wh: continue` 让空壳行永远巡检不到，只能人工点修复。
现在：托管过的行仍去查上游 hooks —— 有指向本平台的 hook 就回填 id，没有才置待修复；
只登记/浏览过（从未托管）的行仍然跳过，避免制造误报。
"""
import contextlib
import json

import pytest


class _Resp:
    def __init__(self, body: str):
        self._body = body.encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _db():
    from src.domains.mgmt.user import org_db
    return org_db


def _exec(sql, args=()):
    from src.domains.mgmt.user import org_db
    with org_db.db_lock:
        c = org_db.db.cursor()
        c.execute(sql, args)
        org_db.db.commit()


def _seed(repo_key, *, webhook_id=0, host_user_id="u-1", host_status="webhook_missing",
          secret="sec-old"):
    from src.domains.mgmt.user.db import _encode_webhook_secret
    from src.kernel.repo_key import parse_repo_key
    owner, name = parse_repo_key(repo_key)[1:3]
    _exec("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
    _exec("INSERT INTO managed_repos (repo_key,repo_owner,repo_name,full_name,webhook_id,"
          "webhook_secret,host_user_id,host_status) VALUES (?,?,?,?,?,?,?,?)",
          (repo_key, owner, name, f"{owner}/{name}", webhook_id,
           _encode_webhook_secret(secret), host_user_id, host_status))


def _cleanup(repo_key):
    _exec("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))


def _read(repo_key):
    d = _db()
    with d.db_lock:
        c = d.db.cursor()
        c.execute("SELECT webhook_id, webhook_secret, host_status FROM managed_repos "
                  "WHERE repo_key=?", (repo_key,))
        return c.fetchone()


def _patch(monkeypatch, R, *, hooks):
    from src.domains.mgmt.user import db as mdb
    monkeypatch.setattr(R.user_db, "get_managed_repos", lambda uid: list(hooks["rows"]))
    monkeypatch.setattr("src.domains.runtime.public.list_vcs_platforms",
                        lambda: {"gitcode"})
    monkeypatch.setattr(R, "_probe_repo_token", lambda u, uid, p: "tok-x")
    monkeypatch.setattr(mdb, "get_webhook_url", lambda: "https://grape.example.com")
    monkeypatch.setattr(mdb, "_rebuild_webhook_url_for_provider",
                        lambda auth, p: f"{auth}/webhook/{p}")
    seen = []

    @contextlib.contextmanager
    def _get(provider, token, url):
        seen.append(url)
        if url.rstrip("/").endswith("/hooks"):
            yield _Resp(json.dumps(hooks["hook_list"]))
        else:
            yield _Resp("{}")

    monkeypatch.setattr(R, "_platform_api_get", _get)
    return seen


def _row(repo_key):
    from src.kernel.repo_key import parse_repo_key
    owner, name = parse_repo_key(repo_key)[1:3]
    return {"repo_key": repo_key, "repo_owner": owner, "repo_name": name,
            "full_name": f"{owner}/{name}", "webhook_id": 0,
            "host_user_id": "u-1", "host_status": "webhook_missing"}


def test_backfills_webhook_id_from_upstream_hook(monkeypatch):
    """上游已有指向本平台的 hook：回填 id，且验签密钥原样保留。"""
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-a"
    _seed(rk)
    hooks = {"rows": [_row(rk)], "hook_list": [
        {"id": 999, "config": {"url": "https://grape.example.com/webhook/gitcode"}}]}
    _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        wid, sec, st = _read(rk)
        assert wid == 999, "应回填上游 hook id"
        from src.domains.mgmt.user.db import _decode_webhook_secret
        assert _decode_webhook_secret(str(sec), repo_key=rk) == "sec-old", "验签密钥不得被清"
        assert st == "webhook_missing", "回填本身不重置托管状态"
    finally:
        _cleanup(rk)


def test_no_upstream_hook_marks_pending_repair(monkeypatch):
    """上游没有指向本平台的 hook：只置待修复，不写任何 id。"""
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-b"
    _seed(rk)
    hooks = {"rows": [_row(rk)], "hook_list": [
        {"id": 7, "config": {"url": "https://other.example.com/hook"}}]}
    _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        wid, _, st = _read(rk)
        assert wid in (0, None), "别人的 hook 不能被认领"
        assert st == "webhook_missing"
    finally:
        _cleanup(rk)


def test_registered_but_never_hosted_row_is_skipped(monkeypatch):
    """只登记过、从未托管的行不探（否则每个登记过的仓都会被报 webhook 丢失）。"""
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-c"
    _seed(rk, host_user_id="", host_status="")
    row = _row(rk)
    row["host_user_id"] = ""
    row["host_status"] = ""
    hooks = {"rows": [row], "hook_list": [
        {"id": 5, "config": {"url": "https://grape.example.com/webhook/gitcode"}}]}
    seen = _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        assert not [u for u in seen if u.rstrip("/").endswith("/hooks")], \
            "未托管行不应触发 hooks 查询"
    finally:
        _cleanup(rk)


def test_rows_with_known_webhook_id_unchanged(monkeypatch):
    """已有 id 的行仍走原判定：上游找得到就不动。"""
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-d"
    _seed(rk, webhook_id=321)
    row = _row(rk)
    row["webhook_id"] = 321
    hooks = {"rows": [row], "hook_list": [
        {"id": 321, "config": {"url": "https://grape.example.com/webhook/gitcode"}}]}
    _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        wid, _, _ = _read(rk)
        assert wid == 321
    finally:
        _cleanup(rk)


def test_get_managed_repos_projects_host_user_id():
    """复审 CS1-17：探活判据依赖 host_user_id，列表查询必须真的投影这一列。

    此前 `get_managed_repos` 的 SELECT 不含该列，`_looks_hosted` 里
    `row.get("host_user_id")` 恒为空 —— 「托管人有值但 host_status 为空」的存量行
    永远进不了探活，验收 2 的盲区只补了一半。
    """
    from src.domains.mgmt.user import db as mdb
    from src.kernel.repo_key import parse_repo_key
    rk = "gitcode:i7632c/repo-e"
    owner, name = parse_repo_key(rk)[1:3]
    _exec("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
    _exec("DELETE FROM user_repos WHERE repo_key=? AND user_id=42", (rk,))
    _exec("INSERT INTO managed_repos (repo_key,repo_owner,repo_name,full_name,webhook_id,"
          "host_user_id,host_status) VALUES (?,?,?,?,0,'u-9','')",
          (rk, owner, name, f"{owner}/{name}"))
    _exec("INSERT INTO user_repos (user_id,repo_key,owner,name,role) VALUES (42,?,?,?,'owner')",
          (rk, owner, name))
    try:
        rows = mdb.get_managed_repos(42)
        mine = [r for r in rows if r["repo_key"] == rk]
        assert mine, "该用户应能看到这条托管行"
        assert mine[0]["host_user_id"] == "u-9", "列表查询必须投影 host_user_id"
    finally:
        _exec("DELETE FROM user_repos WHERE repo_key=? AND user_id=42", (rk,))
        _cleanup(rk)


def test_hosted_row_with_empty_status_is_still_probed(monkeypatch):
    """托管人有值、host_status 为空、webhook_id=0 的行也必须纳入探活（原盲区）。"""
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-f"
    _seed(rk, host_user_id="u-7", host_status="")
    row = _row(rk)
    row["host_user_id"] = "u-7"
    row["host_status"] = ""
    hooks = {"rows": [row], "hook_list": [
        {"id": 88, "config": {"url": "https://grape.example.com/webhook/gitcode"}}]}
    seen = _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        assert [u for u in seen if u.rstrip("/").endswith("/hooks")], "应查询上游 hooks"
        wid, _, _ = _read(rk)
        assert wid == 88, "有托管人的空壳行应回填 id"
    finally:
        _cleanup(rk)


def test_backfills_from_top_level_url_gitcode_shape(monkeypatch):
    """复审 P1-1：GitCode/Gitee v5 的 hook URL 在**顶层 url**（GitHub 才是 config.url）。

    只认 config.url 会让主力平台的存量行永远回填不到、还被误标 webhook_missing。
    """
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-g"
    _seed(rk, host_user_id="u-1", host_status="")
    row = _row(rk)
    row["host_status"] = ""
    hooks = {"rows": [row], "hook_list": [
        {"id": 999, "url": "https://grape.example.com/webhook/gitcode"}]}
    _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        wid, sec, _ = _read(rk)
        assert wid == 999, "顶层 url 形态（GitCode/Gitee）必须能回填"
        from src.domains.mgmt.user.db import _decode_webhook_secret
        assert _decode_webhook_secret(str(sec), repo_key=rk) == "sec-old"
    finally:
        _cleanup(rk)


def test_top_level_url_other_platform_is_not_claimed(monkeypatch):
    """顶层 url 指向别处时同样不能认领。"""
    from src.domains.mgmt.routes import repos as R
    rk = "gitcode:i7632c/repo-h"
    _seed(rk, host_user_id="u-1", host_status="")
    row = _row(rk)
    row["host_status"] = ""
    hooks = {"rows": [row], "hook_list": [
        {"id": 5, "url": "https://other.example.com/hook"}]}
    _patch(monkeypatch, R, hooks=hooks)
    try:
        R._probe_stale_repos("u-1")
        wid, _, _ = _read(rk)
        assert wid in (0, None), "别人的 hook 不能认领"
    finally:
        _cleanup(rk)

