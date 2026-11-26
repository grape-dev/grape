"""Issue #3751：runtime 凭据拒绝事实台账（`grape_t_obs_runtime_credential_rejects`）。

钉死四件容易回归的事：
1. **只存指纹不存明文**：`token_fp` 恒为 `sha256:<12>` 或 `absent`，任何长度的 token
   前缀/子串都不得落库（#860 脱敏成果，#3750 同口径）；
2. **写入不阻塞**：有界队列，队满丢弃并计数，不抛、不重试轰炸；
3. **窗口计数按 (指纹, IP)**：只数窗口内、按 (token_fp, ip) 分组（不同 IP / 不同指纹不聚合），
   存在期外的维度不出现在结果里、存在期内但窗口内为 0 的维度必须出现（值 0 → resolved）；
4. **建表与归属**：DDL 登记在 `db_setup._NEW_TABLES`，归属清单登记为 insight 域，带
   `(created_at, token_fp, ip)` 索引。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import runtime_credential_rejects as rr  # noqa: E402

TOKEN = "rta_3751StaleWorkerCredential"
OTHER_TOKEN = "rta_3751AnotherCredential"
IP = "124.243.148.211"
OTHER_IP = "203.0.113.9"


def _clean():
    rr.reset_sampling()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute("DELETE FROM grape_t_obs_runtime_credential_rejects")
        db.commit()


def _rows():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_fp, ip, method, path, reason, credential_id,"
                  " credential_status, created_at FROM grape_t_obs_runtime_credential_rejects"
                  " ORDER BY id")
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _insert(token_fp, ip, created_at, reason="not_found"):
    import uuid
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT INTO grape_t_obs_runtime_credential_rejects (id, token_fp, ip, method, path,"
            " reason, credential_id, credential_status, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, token_fp, ip, "POST", "/api/runtime/claim", reason, 0, "", created_at))
        db.commit()


def _iso(dt):
    return dt.isoformat()


class TestFingerprintAndDim:
    def test_fingerprint_is_sha256_short_and_irreversible(self):
        fp = rr.token_fingerprint(TOKEN)
        assert fp.startswith("sha256:")
        assert len(fp) == len("sha256:") + 12
        assert fp != rr.token_fingerprint(OTHER_TOKEN)
        assert TOKEN not in fp
        assert TOKEN[:10] not in fp

    def test_dim_key_groups_by_fingerprint_and_ip(self):
        a = rr.dim_key("sha256:aaaaaaaaaaaa", IP)
        b = rr.dim_key("sha256:aaaaaaaaaaaa", OTHER_IP)
        c = rr.dim_key("sha256:bbbbbbbbbbbb", IP)
        assert a == "cred:sha256:aaaaaaaaaaaa@ip:124.243.148.211"
        assert len({a, b, c}) == 3, "同指纹不同 IP / 同 IP 不同指纹必须各自成维"
        assert rr.dim_key("", "") == "cred:-@ip:-"


class TestRecord:
    def setup_method(self):
        _clean()

    def teardown_method(self):
        rr.flush(timeout=2.0)
        _clean()

    def test_record_writes_fingerprint_and_diagnostics(self):
        assert rr.record_reject(token=TOKEN, ip=IP, method="post",
                                path="/api/runtime/claim?x=1", reason="inactive",
                                credential_id=159, credential_status="revoked") is True
        rows = _rows()
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["token_fp"] == rr.token_fingerprint(TOKEN)
        assert row["ip"] == IP
        assert row["method"] == "POST", "method 统一大写，便于按动作聚合"
        assert row["path"] == "/api/runtime/claim", "query 必须剥掉（防 token 混进 path 列）"
        assert row["reason"] == "inactive"
        assert row["credential_id"] == 159
        assert row["credential_status"] == "revoked"

    def test_plaintext_token_never_persisted(self):
        rr.record_reject(token=TOKEN, ip=IP, path="/api/runtime/whoami", reason="not_found")
        row = _rows()[0]
        joined = " ".join(str(v) for v in row.values())
        assert TOKEN not in joined
        assert TOKEN[:10] not in joined

    def test_long_path_is_truncated(self):
        rr.record_reject(token=TOKEN, ip=IP, path="/api/runtime/" + "a" * 500)
        assert len(_rows()[0]["path"]) == rr.MAX_PATH_LEN

    def test_long_ip_is_truncated(self):
        """X-Forwarded-For 首段由请求方任意构造：ip 列必须封顶，不能撑爆行/维度键。"""
        rr.record_reject(token=TOKEN, ip="X" * 500, path="/api/runtime/claim")
        row = _rows()[0]
        assert len(row["ip"]) == rr.MAX_IP_LEN == 64


class TestSampling:
    """同一 (指纹, IP) 每采样窗口最多落 1 行：行数不能由未认证请求方任意放大。"""

    def setup_method(self):
        _clean()

    def teardown_method(self):
        rr.flush(timeout=2.0)
        _clean()

    def test_same_dimension_sampled_within_window(self):
        results = [rr.record_reject(token=TOKEN, ip=IP, path="/api/runtime/claim")
                   for _ in range(100)]
        assert results[0] is True
        assert sum(results) == 1, "同维度同窗口只应落 1 行，其余只计数"
        rows = _rows()
        assert len(rows) == 1, rows

    def test_counter_still_counts_sampled_out_rejects(self):
        from src.domains.insight.observability import RUNTIME_CREDENTIAL_REJECTED_TOTAL
        counter = RUNTIME_CREDENTIAL_REJECTED_TOTAL.labels(reason="not_found")
        before = counter._value.get()
        for _ in range(10):
            rr.record_reject(token=TOKEN, ip=IP)
        assert counter._value.get() - before == 10, "采样不得影响速率观测（计数器每次都自增）"

    def test_different_dimensions_each_sampled(self):
        assert rr.record_reject(token=TOKEN, ip=IP) is True
        assert rr.record_reject(token=OTHER_TOKEN, ip=IP) is True
        assert rr.record_reject(token=TOKEN, ip=OTHER_IP) is True
        assert len(_rows()) == 3, "不同 (指纹, IP) 各自独立采样"

    def test_log_sampler_is_independent_window(self):
        assert rr.accept_log_sample(rr.token_fingerprint(TOKEN), IP) is True
        assert rr.accept_log_sample(rr.token_fingerprint(TOKEN), IP) is False
        rr.reset_sampling()
        assert rr.accept_log_sample(rr.token_fingerprint(TOKEN), IP) is True

    def test_long_ip_tail_is_one_dimension_for_ledger_and_log(self):
        """采样键与落库维度同口径：>64 字符长尾不能绕过采样放大台账/日志。"""
        prefix = "Y" * rr.MAX_IP_LEN
        fp = rr.token_fingerprint(TOKEN)
        results = [rr.record_reject(token=TOKEN, ip=f"{prefix}-tail-{i}")
                   for i in range(10)]
        assert sum(results) == 1, results
        rows = _rows()
        assert len(rows) == 1, rows
        assert rows[0]["ip"] == prefix
        assert [rr.accept_log_sample(fp, f"{prefix}-tail-{i}") for i in range(10)].count(True) == 1


class TestQueueFull:
    def test_queue_full_drops_without_raising(self):
        rec = rr._RejectRecorder(maxsize=1)
        assert rec.record(rr.token_fingerprint(TOKEN), IP) is True
        assert rec.record(rr.token_fingerprint(TOKEN), IP) is False
        assert rec.dropped == 1
        assert rec.stats()["dropped"] == 1


class TestCountRecent:
    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def test_window_and_grouping(self):
        now = datetime.now(timezone.utc)
        fp_a = rr.token_fingerprint(TOKEN)
        fp_b = rr.token_fingerprint(OTHER_TOKEN)
        _insert(fp_a, IP, _iso(now))
        _insert(fp_a, IP, _iso(now - timedelta(seconds=10)))
        _insert(fp_a, IP, _iso(now - timedelta(minutes=20)))   # 窗口外（但仍可能在存在期内）
        _insert(fp_a, OTHER_IP, _iso(now))
        _insert(fp_b, IP, _iso(now))

        from src.kernel.session_manager import db, db_lock
        with db_lock:
            counts = rr.count_recent(db.cursor(), window_sec=600)
        assert counts.get(rr.dim_key(fp_a, IP)) == 2, counts
        assert counts.get(rr.dim_key(fp_a, OTHER_IP)) == 1, "不同 IP 必须各自计数"
        assert counts.get(rr.dim_key(fp_b, IP)) == 1, "不同指纹必须各自计数"

    def test_presence_keeps_dimension_with_zero_window_count(self):
        """存在期内、窗口内为 0 的维度必须出现在结果里（value=0）→ 事件才能 resolved。"""
        now = datetime.now(timezone.utc)
        fp = rr.token_fingerprint(TOKEN)
        _insert(fp, IP, _iso(now - timedelta(minutes=15)))     # 窗口(10min)外、存在期(30min)内
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            counts = rr.count_recent_split(db.cursor(), window_sec=600, presence_sec=1800)
        assert counts == {rr.dim_key(fp, IP): 0}, counts

    def test_expired_dimension_disappears(self):
        now = datetime.now(timezone.utc)
        fp = rr.token_fingerprint(TOKEN)
        _insert(fp, IP, _iso(now - timedelta(minutes=45)))     # 存在期(30min)外
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            counts = rr.count_recent_split(db.cursor(), window_sec=600, presence_sec=1800)
        assert counts == {}, counts


class TestRetention:
    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def test_cleanup_removes_only_expired_rows(self):
        now = datetime.now(timezone.utc)
        fp = rr.token_fingerprint(TOKEN)
        _insert(fp, IP, _iso(now - timedelta(days=rr.RETENTION_DAYS + 1)))
        _insert(fp, IP, _iso(now))
        rr._last_cleanup = 0.0
        removed = rr.maybe_cleanup(interval=0)
        assert removed == 1, removed
        assert len(_rows()) == 1


class TestSchema:
    def test_table_registered_for_creation(self):
        from src.api import db_setup
        names = [n for n, _ in db_setup._NEW_TABLES]
        assert "grape_t_obs_runtime_credential_rejects" in names

    def test_table_owned_by_insight(self):
        from src.kernel import table_ownership as own
        own.reload_manifest()
        assert own.owner_of("grape_t_obs_runtime_credential_rejects") == "insight"

    def test_indexes_cover_window_and_cleanup(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            rows = c.execute("SELECT name, sql FROM sqlite_master WHERE type='index'"
                             " AND name='idx_grape_t_obs_runtime_credential_rejects_time_dim'").fetchall()
            assert rows, "窗口计数/留存清理都以 created_at 范围开头，索引必须存在"
            sql = (rows[0][1] or "").replace(" ", "").lower()
            assert "(created_at,token_fp,ip)" in sql, sql