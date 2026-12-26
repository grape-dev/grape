import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import logs as lg

UID = 9911
REPO = "gitcode:org/log-mine"
OTHER = "gitcode:org/log-theirs"
MARK = "lgt"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM obs_log WHERE source LIKE ? OR msg LIKE ?", (MARK + "%", "%" + MARK + "%"))
            c.execute("DELETE FROM agent_runtimes WHERE credential_id IN"
                      " (SELECT id FROM runtime_credentials WHERE name LIKE ?)", (MARK + "%",))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (MARK + "%",))
        except Exception:
            pass
        db.commit()


def _grant(repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _mk_cred(name, token, device="dev-lg"):
    import hashlib
    from src.kernel.session_manager import db, db_lock
    h = hashlib.sha256(token.encode()).hexdigest()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status)"
                  " VALUES (?,?,?,'global','active')", (h, MARK + name, device))
        db.commit()
        c.execute("SELECT id FROM runtime_credentials WHERE token_hash=?", (h,))
        return int(c.fetchone()[0])


def _rows(**kw):
    from src.kernel.session_manager import db, db_lock
    sql = "SELECT * FROM obs_log"
    conds, params = [], []
    for k, v in kw.items():
        conds.append(f"{k}=?")
        params.append(v)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()



def test_redact_masks_credentials_only():
    s1 = "调用失败 token=grape_ABCdef123456 gcw_zzz999 handled"
    out = lg.redact(s1)
    assert "grape_ABCdef123456" not in out and "gcw_zzz999" not in out
    assert "***" in out
    assert lg.redact("password=Sup3rSecret!") == "password=***"
    assert "://user:***@" in lg.redact("mysql://user:pass@10.0.0.1:3306/db")
    assert "Bearer ***" in lg.redact("Authorization: Bearer abc.def.ghi")
    assert lg.redact(lg.redact(s1)) == lg.redact(s1), "脱敏应幂等"
    plain = "worker 10.0.0.2 心跳失败 code=500"
    assert lg.redact(plain) == plain


def test_extract_context_from_worker_line():
    line = ("[task t_deadbeef00] [seq=588|issue:#1|agent:coding|"
            "repo:gitcode:requiredsa/hello-html] engine crashed")
    task_id, repo = lg.extract_context(line)
    assert task_id == "t_deadbeef00"
    assert repo == "gitcode:requiredsa/hello-html"
    _, repo2 = lg.extract_context("... repo:owner/name ...")
    assert repo2 == "gitcode:owner/name"
    assert lg.extract_context("no context here") == ("", "")
    # 现网 ACP/hermes 行把任务号写在括号里，不是 `[task t_x]`
    tid2, _ = lg.extract_context("(seq=274016 task_id=t_222b07c9d3dc …) contract missing")
    assert tid2 == "t_222b07c9d3dc"
    tid3, _ = lg.extract_context("engine task=t_abc123def4 exit=1")
    assert tid3 == "t_abc123def4"
    # 引擎 id：正文里的数字形态
    assert lg.extract_runtime_id("report runtime_id=17955 seq=1") == 17955
    assert lg.extract_runtime_id("engine_id:7 timeout") == 7
    assert lg.extract_runtime_id("no engine id here") == 0
    # 裸 runtime= 仍是引擎主键的现网写法；但版本号/耗时同形，不能当主键落列
    assert lg.extract_runtime_id("claim_by_tag: runtime=17590 has no verified executor") == 17590
    assert lg.extract_runtime_id("runtime=1(opencode-worker-123249) skill=chat") == 1
    assert lg.extract_runtime_id("boot runtime=3.12 python runtime_id=17955") == 17955
    assert lg.extract_runtime_id("runtime=3.12 started") == 0
    assert lg.extract_runtime_id("runtime: 1.5s elapsed") == 0
    assert lg.extract_runtime_id("runtime=3.12s boot") == 0



def test_ingest_only_warning_error_and_is_idempotent():
    recs = [
        {"ts": "2026-10-17T10:00:00+00:00", "level": "INFO", "msg": f"info line {MARK}", "source": MARK + "s"},
        {"ts": "2026-10-17T10:00:01+00:00", "level": "WARNING", "msg": f"warn line {MARK}", "source": MARK + "s"},
        {"ts": "2026-10-17T10:00:02+00:00", "level": "ERROR", "msg": f"err line {MARK}", "source": MARK + "s"},
    ]
    n = lg.ingest(recs)
    assert n == 2, "INFO 必须丢弃，只落 W/E"
    assert len(_rows(source=MARK + "s")) == 2
    assert lg.ingest(recs) == 0
    assert len(_rows(source=MARK + "s")) == 2, "重复上报不得重复落行"


def test_ingest_keeps_version_like_runtime_token_out_of_column():
    """`runtime=3.12` 是版本/耗时写的，不是引擎主键：落进列会让 `?runtime_id=` 误命中。"""
    rec = {"ts": "2026-10-17T10:01:30+00:00", "level": "ERROR", "source": MARK + "v",
           "msg": f"engine boot failed runtime=3.12 python=3.12 {MARK}"}
    assert lg.ingest([rec]) == 1
    row = _rows(source=MARK + "v")[0]
    assert row["runtime_id"] == 0


def test_ingest_redacts_and_extracts_context():
    rec = {"ts": "2026-10-17T10:01:00+00:00", "level": "ERROR", "source": MARK + "w",
           "msg": f"[task t_deadbeef00] [seq=1|agent:coding|repo:{REPO}] token=grape_SECRETVALUE12345 失败 {MARK}"}
    assert lg.ingest([rec]) == 1
    row = _rows(source=MARK + "w")[0]
    assert row["task_id"] == "t_deadbeef00"
    assert row["repo_key"] == REPO, "应从正文抽出仓库，否则用户面看不到"
    assert "grape_SECRETVALUE12345" not in row["msg"], "入库前必须打码"



def _seed_scoped():
    lg.ingest([
        {"ts": "2026-10-17T10:02:00+00:00", "level": "ERROR", "source": MARK + "a",
         "repo_key": REPO, "msg": f"mine {MARK}"},
        {"ts": "2026-10-17T10:02:01+00:00", "level": "ERROR", "source": MARK + "b",
         "repo_key": OTHER, "msg": f"theirs {MARK}"},
        {"ts": "2026-10-17T10:02:02+00:00", "level": "ERROR", "source": MARK + "c",
         "repo_key": "", "msg": f"master 进程级 {MARK}"},
    ])


def test_query_only_returns_visible_repo_logs():
    _grant(REPO)
    _seed_scoped()
    user = {"id": UID, "username": "u", "org_id": 0}
    res = lg.query(user, limit=100)
    keys = {i["repo_key"] for i in res["items"]}
    assert REPO in keys
    assert OTHER not in keys, "他人仓库日志不可见"
    assert "" not in keys, "无 repo 维度的主控/平台日志不进用户面"
    assert res["total"] == 1


def test_query_out_of_scope_repo_raises():
    _grant(REPO)
    user = {"id": UID, "username": "u", "org_id": 0}
    with pytest.raises(Exception):
        lg.query(user, repo="org/log-theirs")


def test_query_filters_level_keyword_and_scope():
    _grant(REPO)
    lg.ingest([
        {"ts": "2026-10-17T10:03:00+00:00", "level": "WARNING", "source": MARK + "f",
         "repo_key": REPO, "msg": f"alpha {MARK}"},
        {"ts": "2026-10-17T10:03:01+00:00", "level": "ERROR", "source": MARK + "f",
         "repo_key": REPO, "msg": f"beta {MARK}"},
    ])
    user = {"id": UID, "username": "u", "org_id": 0}
    only_err = lg.query(user, level="ERROR", q="beta")
    assert only_err["total"] == 1 and only_err["items"][0]["msg"].endswith(MARK)
    assert only_err["facets"]["levels"] == {"ERROR": 1}
    only_warn = lg.query(user, level="WARNING")
    assert only_warn["total"] == 1
    page1 = lg.query(user, limit=1, offset=0)
    page2 = lg.query(user, limit=1, offset=1)
    assert page1["items"][0]["id"] != page2["items"][0]["id"]


def test_no_visible_repo_returns_empty():
    user = {"id": 424242, "username": "nobody", "org_id": 0}
    res = lg.query(user)
    assert res["total"] == 0 and res["items"] == []



def test_cleanup_removes_expired_rows_only():
    old = (datetime.now(timezone.utc) - timedelta(days=lg.RETENTION_DAYS + 2)).isoformat()
    new = datetime.now(timezone.utc).isoformat()
    lg.ingest([
        {"ts": old, "level": "ERROR", "source": MARK + "old", "repo_key": REPO, "msg": f"old {MARK}"},
        {"ts": new, "level": "ERROR", "source": MARK + "new", "repo_key": REPO, "msg": f"new {MARK}"},
    ])
    assert len(_rows(source=MARK + "old")) == 1
    n = lg.cleanup()
    assert n >= 1
    assert _rows(source=MARK + "old") == []
    assert len(_rows(source=MARK + "new")) == 1



def test_routes_logs_query_ingest_and_auth():
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app

    _grant(REPO)
    _seed_scoped()
    token = "rta_" + MARK + "token123456"
    _mk_cred("w1", token, device="dev-" + MARK)

    user = {"id": UID, "username": "u", "org_id": 0, "org_role": "owner"}
    app.dependency_overrides[require_org_member] = lambda: user
    try:
        with TestClient(app) as cli:
            r = cli.get("/api/obs/logs")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["total"] == 1 and body["items"][0]["repo_key"] == REPO
            r = cli.get("/api/obs/logs", params={"repo": "org/log-theirs"})
            assert r.status_code == 404, r.text
            r = cli.get("/api/obs/logs/sources")
            assert r.status_code == 200 and isinstance(r.json()["sources"], list)
    finally:
        app.dependency_overrides.pop(require_org_member, None)

    with TestClient(app) as cli:
        r = cli.post("/api/obs/logs/ingest", json={"records": [{"level": "ERROR", "msg": "x"}]})
        assert r.status_code == 401, r.text
        r = cli.post("/api/obs/logs/ingest",
                     headers={"Authorization": f"Bearer {token}"},
                     json={"records": [
                         {"level": "ERROR", "msg": f"[task t_cafebabe01] [repo:{REPO}] boom {MARK}"},
                         {"level": "INFO", "msg": f"ignored {MARK}"},
                     ]})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["ingested"] == 1, j
        assert j["source"] == "dev-" + MARK, j
    rows = _rows(source="dev-" + MARK)
    assert len(rows) == 1 and rows[0]["task_id"] == "t_cafebabe01" and rows[0]["repo_key"] == REPO

    # Issue #6492：worker 心跳 log_lines 携带行级 task_id / runtime_id（执行上下文
    # 打标）→ obs_log 行不再恒空/0；旧 worker 不带 → 空值落库不阻断。
    from src.domains.runtime.routes.runtime import LogLineBody
    tagged = LogLineBody(ts="2026-10-17T10:30:00+00:00", level="WARNING",
                         message=f"[repo:{REPO}] worker tagged {MARK}",
                         task_id="t_worker0001", runtime_id=42)
    legacy = LogLineBody(ts="2026-10-17T10:30:01+00:00", level="WARNING",
                         message=f"[repo:{REPO}] worker legacy {MARK}")
    assert tagged.task_id == "t_worker0001" and tagged.runtime_id == 42
    n = lg.ingest([
        {"ts": tagged.ts, "level": tagged.level, "component": "worker",
         "msg": tagged.message, "source": "dev-" + MARK,
         "task_id": tagged.task_id or "", "runtime_id": tagged.runtime_id or 0},
        {"ts": legacy.ts, "level": legacy.level, "component": "worker",
         "msg": legacy.message, "source": "dev-" + MARK,
         "task_id": legacy.task_id or "", "runtime_id": legacy.runtime_id or 0},
    ])
    assert n == 2
    _rows_w = {r["msg"]: r for r in _rows(source="dev-" + MARK) if "worker" in (r["msg"] or "")}
    assert _rows_w[tagged.message]["task_id"] == "t_worker0001"
    assert _rows_w[tagged.message]["runtime_id"] == 42
    assert _rows_w[legacy.message]["task_id"] == "" and _rows_w[legacy.message]["runtime_id"] == 0


def test_heartbeat_log_lines_runtime_id_fallback(monkeypatch, tmp_path):
    """Issue #6492 Spec 补修（QA 复审）：心跳落库 runtime_id 解析回退。

    走线上心跳端点（与生产同一条 ingest 路径）：
    - 行内显式 runtime_id 优先；
    - 行内缺失且心跳 runtime_ids 恰为单值 → 回退该值（凭据下唯一在线 runtime，
      行级归属无歧义）；
    - 多值 runtime_ids 不猜（落 0，宁缺勿错；新 worker 行内打标上线后自愈）。
    """
    import asyncio
    monkeypatch.setattr("src.kernel.config.LOG_DIR", str(tmp_path))
    monkeypatch.setattr("src.kernel.worker_package.worker_code_version", lambda: "test-ver")
    from src.domains.runtime.routes import runtime as rt

    class _Req:
        headers = {}
        class client:
            host = "127.0.0.1"

    _grant(REPO)
    token = "rta_" + MARK + "fb123456789"
    cid = _mk_cred("fb", token, device="dev-" + MARK)

    def _hb(log_lines, runtime_ids):
        body = rt.HeartbeatBody(runtime_ids=runtime_ids, log_lines=log_lines)
        return asyncio.run(rt.runtime_heartbeat(body, _Req(), credential_id=cid))

    _hb([rt.LogLineBody(level="WARNING", message=f"[repo:{REPO}] single fallback {MARK}")], [17])
    _hb([rt.LogLineBody(level="WARNING", message=f"[repo:{REPO}] multi fallback {MARK}")], [3, 4])
    _hb([rt.LogLineBody(level="WARNING", message=f"[repo:{REPO}] inline wins {MARK}",
                        runtime_id=42)], [17])

    _fb = {r["msg"]: r["runtime_id"] for r in _rows(source="dev-" + MARK)}
    assert _fb[f"[repo:{REPO}] single fallback {MARK}"] == 17, \
        "单 runtime 心跳的日志行必须回退到该 runtime_id"
    assert _fb[f"[repo:{REPO}] multi fallback {MARK}"] == 0, \
        "多 runtime 凭据无行级归属线索，不得猜"
    assert _fb[f"[repo:{REPO}] inline wins {MARK}"] == 42, \
        "行内显式 runtime_id 必须优先于回退"

