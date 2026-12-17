"""Issue #3878：服务端凭据拒绝可观测——定位字段 + 候选诊断 + (ip, hash8) 聚合告警。

- HTTP 层（真实 FastAPI 装配）：被吊销凭据 POST /register → 401，拒绝日志必须带
  hash 前 8 位 / UA / 请求体 device_name 与引擎名 / 候选凭据诊断（revoked + 其
  引擎行）；未知 token → diag=unknown。
- 聚合层：滑动窗口计数、达阈值恰一条聚合 ERROR、抑制期内不重复、窗口过后再触发。
- 指标层：`grape_runtime_credential_rejected_total{ip_bucket,hash_bucket,diag}`
  随拒绝递增（标签归一 + 组合基数上限，未认证请求不得打爆时序基数）。
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
import uuid

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.runtime.routes import runtime as rt  # noqa: E402

TOKEN = "rta_issue3878_observability"
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
UA = "Python/3.10 aiohttp/3.14.3"


@pytest.fixture(autouse=True)
def _reset_reject_state(monkeypatch, tmp_path):
    """聚合状态隔离 + 阈值窗口 env 固定（非法覆盖不参与本套）。"""
    monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_THRESHOLD", "3")
    monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_WINDOW", "100")
    rt._CRED_REJECT_STATE.clear()
    yield
    rt._CRED_REJECT_STATE.clear()


def _seed_credential(status: str, engines=("opencode", "hermes")):
    """造一条指定状态的凭据 + 引擎行，返回 (cid, [rid,...])。"""
    name = f"cred-3878-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at) VALUES (?, ?, ?, 'global', '', ?, '')",
            (TOKEN_HASH, name, "worker-3878", status))
        cid = c.lastrowid
        rids = []
        for eng in engines:
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, status, healthy, "
                "installed, scope, last_seen_at) VALUES (?, ?, 'online', 1, 1, 'global', '')",
                (cid, eng))
            rids.append(c.lastrowid)
        db.commit()
    return cid, rids, name


def _cleanup(cid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


@pytest.fixture()
def api_client():
    from src.domains.runtime.routes.runtime import router

    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)


class TestRejectLogFields:
    def test_revoked_credential_log_carries_locating_fields(self, api_client, caplog):
        """被吊销凭据注册：401 + hash8/ua/device_name/engines/候选诊断/引擎行。"""
        cid, rids, name = _seed_credential("revoked")
        try:
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                resp = api_client.post(
                    "/api/runtime/register",
                    json={"device_name": "worker-3878",
                          "runtimes": [{"name": "opencode", "version": "1.0"},
                                       {"name": "hermes", "version": "1.0"}]},
                    headers={"Authorization": f"Bearer {TOKEN}", "User-Agent": UA})
            assert resp.status_code == 401
            warn = [r.getMessage() for r in caplog.records
                    if "runtime credential rejected:" in r.getMessage()]
            assert len(warn) == 1, "拒绝日志必须恰好一条"
            msg = warn[0]
            # Issue #3751 合成单一日志后：明文前缀（凭据材料）改为不可逆指纹
            assert "fp=sha256:" in msg
            assert TOKEN[:10] not in msg, "明文前缀同样是凭据材料（#860）"
            assert f"hash={TOKEN_HASH[:8]}" in msg, "hash 前 8 位可对表 token_hash"
            assert f"ua='{UA}'" in msg
            assert "device_name=worker-3878" in msg, "注册体 device_name 必须带出"
            assert "'opencode'" in msg and "'hermes'" in msg, "注册体引擎名必须带出"
            assert f"cred id={cid}" in msg and f"name='{name}'" in msg
            assert "status=revoked" in msg, "候选诊断必须指出凭据已被吊销"
            assert "candidate_engines=" in msg
            assert str(rids[0]) in msg, "候选引擎行 id 必须带出（运维对表 engine_id）"
        finally:
            _cleanup(cid)

    def test_unknown_token_diag_and_no_body_fields(self, api_client, caplog):
        """未知 token：diag=unknown、无候选行；device_name 取不到时打 '-'。"""
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            resp = api_client.post(
                "/api/runtime/register",
                json={"device_name": "mistryped-worker",
                      "runtimes": [{"name": "opencode", "version": "1.0"}]},
                headers={"Authorization": "Bearer rta_3878_never_issued"})
        assert resp.status_code == 401
        warn = [r.getMessage() for r in caplog.records
                if "runtime credential rejected:" in r.getMessage()]
        assert len(warn) == 1
        msg = warn[0]
        assert "cred=unknown(no row for this hash)" in msg
        assert "device_name=mistryped-worker" in msg

    def test_device_name_control_chars_are_stripped(self, api_client, caplog):
        """device_name 含换行/控制字符时清洗，不能伪造日志行。"""
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            resp = api_client.post(
                "/api/runtime/register",
                json={"device_name": "evil\nFAKE credential rejected line",
                      "runtimes": [{"name": "opencode", "version": "1.0"}]},
                headers={"Authorization": "Bearer rta_3878_never_issued"})
        assert resp.status_code == 401
        msg = [r.getMessage() for r in caplog.records
               if "runtime credential rejected:" in r.getMessage()][0]
        assert "\nFAKE" not in msg
        assert "device_name=evilFAKE credential rejected line" in msg

    def test_valid_credential_passes_without_reject_log(self, api_client, caplog):
        """active 凭据照常通过（回归看护：拒绝留痕不误伤正常注册）。"""
        cid, _rids, _name = _seed_credential("active")
        try:
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                resp = api_client.post(
                    "/api/runtime/register",
                    json={"device_name": "worker-3878",
                          "runtimes": [{"name": "opencode", "version": "1.0"}],
                          "local_skills": []},
                    headers={"Authorization": f"Bearer {TOKEN}"})
            assert resp.status_code == 200, resp.text
            assert not [r for r in caplog.records
                        if "runtime credential rejected:" in r.getMessage()]
        finally:
            _cleanup(cid)


class TestBurstAggregation:
    def test_burst_fires_once_then_suppresses_then_rearms(self, caplog):
        """窗口内达阈值恰一条聚合 ERROR；抑制期内继续计数不出声；窗口过后再触发。"""
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            assert rt._record_credential_rejection("9.9.9.9", "aabbccdd", "revoked",
                                                   now_ts=1000)["burst_alarm"] is False
            assert rt._record_credential_rejection("9.9.9.9", "aabbccdd", "revoked",
                                                   now_ts=1010)["burst_alarm"] is False
            fired = rt._record_credential_rejection("9.9.9.9", "aabbccdd", "revoked",
                                                    now_ts=1020)
        assert fired["burst_alarm"] is True and fired["count_in_window"] == 3
        errors = [r.getMessage() for r in caplog.records
                  if "runtime credential rejected burst" in r.getMessage()]
        assert len(errors) == 1 and "9.9.9.9" in errors[0] and "aabbccdd" in errors[0]

        # 抑制期内继续命中：计数增长但不再出声
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            for _t in (1030, 1040):
                assert rt._record_credential_rejection("9.9.9.9", "aabbccdd", "revoked",
                                                      now_ts=_t)["burst_alarm"] is False
        assert not [r for r in caplog.records
                    if "runtime credential rejected burst" in r.getMessage()]

        # 窗口滑过（距上次告警 ≥100s）：滑窗内 ≥3 次且抑制期已过 → 再触发一条
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            again = rt._record_credential_rejection("9.9.9.9", "aabbccdd", "revoked",
                                                   now_ts=1125)
        assert again["burst_alarm"] is True
        assert len([r for r in caplog.records
                    if "runtime credential rejected burst" in r.getMessage()]) == 1

    def test_below_threshold_no_alarm(self, caplog):
        """未达阈值（现场 token 抄错 1-2 次的形态）不得聚合告警。"""
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            rt._record_credential_rejection("8.8.8.8", "11223344", "unknown", now_ts=1)
            rt._record_credential_rejection("8.8.8.8", "11223344", "unknown", now_ts=2)
        assert not [r for r in caplog.records
                    if "runtime credential rejected burst" in r.getMessage()]

    def test_keys_isolated_by_ip_and_hash(self):
        """(ip, hash8) 独立计数：同 IP 换凭据（重签后）不背旧窗口。"""
        for _ in range(3):
            rt._record_credential_rejection("7.7.7.7", "old00001", "revoked", now_ts=10)
        first = rt._record_credential_rejection("7.7.7.7", "new00002", "revoked", now_ts=10)
        assert first["count_in_window"] == 1 and first["burst_alarm"] is False


class TestRejectMetric:
    def test_counter_incremented_per_rejection(self):
        """归一标签的计数器随拒绝递增（原始 ip/hash 不入标签）。"""
        m = rt._cred_reject_metrics()
        if not m:
            pytest.skip("prometheus_client 不可用（worker 包路径）")
        from src.domains.insight.observability import registry as _obs_registry
        _labels = {"ip_bucket": "6.6.6.0/24", "hash_bucket": "38", "diag": "revoked"}
        _before = _obs_registry.get_sample_value(
            "grape_runtime_credential_rejected_total", _labels) or 0.0
        for _ in range(3):
            rt._record_credential_rejection("6.6.6.6", "3878feed", "revoked", now_ts=10)
        _after = _obs_registry.get_sample_value(
            "grape_runtime_credential_rejected_total", _labels)
        assert _after is not None and _after - _before == 3.0

    def test_metric_label_cardinality_is_capped(self, monkeypatch):
        """新增标签组合达上限后归入 overflow 哨兵，时序基数保持有界。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_SERIES", "2")
        monkeypatch.setattr(rt, "_CRED_REJECT_METRIC_LAST_PRUNE", 0.0)
        rt._CRED_REJECT_METRIC_SERIES.clear()
        try:
            assert rt._cred_metric_labels("1.1.1.1", "aa000000", "revoked", now_ts=1) == (
                "1.1.1.0/24", "aa", "revoked")
            assert rt._cred_metric_labels("2.2.2.2", "bb000000", "unknown", now_ts=1) == (
                "2.2.2.0/24", "bb", "unknown")
            assert rt._cred_metric_labels("3.3.3.3", "cc000000", "revoked", now_ts=1) == (
                "overflow", "overflow", "revoked")
        finally:
            rt._CRED_REJECT_METRIC_SERIES.clear()
            monkeypatch.setattr(rt, "_CRED_REJECT_METRIC_LAST_PRUNE", 0.0)

    def test_registry_children_stay_bounded_across_window_rotation(self, monkeypatch):
        """第四轮复审 Required：回收组合必须同步移除 registry child，跨窗口轮换仍有界。

        修前 `_cred_metric_series_prune` 只 pop 内部字典，`_m.labels(...).inc()` 已在
        insight `CollectorRegistry` 里建好的 child 不会回收（prometheus_client 无自动
        回收）——复审实测 dict=500 而 child=19,999，`/metrics` 时序与内存随轮换线性增长。
        本用例走真实 inc 路径（`_record_credential_rejection`），跨 4 个告警窗口各灌满
        一轮新组合，断言 child 数不随轮换增长，并断言被回收组合的时序真的消失。
        """
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_SERIES", "20")
        monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_WINDOW", "60")
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_KEYS", "100000")
        rt._CRED_REJECT_METRIC_SERIES.clear()
        monkeypatch.setattr(rt, "_CRED_REJECT_METRIC_LAST_PRUNE", 0.0)
        try:
            m = rt._cred_reject_metrics()
            if not m:
                pytest.skip("prometheus_client 不可用（worker 包路径）")
            from src.domains.insight.observability import registry as _obs_registry
            _base = len(m._metrics)          # 前序用例可能已建 child，只断言增量
            _cap = 20
            for _w in range(4):
                _ts = 1000 + _w * 70          # 每轮都跨过 60s 窗口与 60s 摊还间隔
                for _i in range(_cap):
                    rt._record_credential_rejection(
                        f"198.18.{_w}.{_i}.9", f"{_i:02x}aa{_w}000", "revoked", now_ts=_ts)
                assert len(rt._CRED_REJECT_METRIC_SERIES) <= _cap
                # 暴露时序集合 ≡ 字典：每轮只允许「上限 + overflow 变体」个 child
                assert len(m._metrics) <= _base + _cap + 3, (
                    f"窗口 {_w} registry child 越界：{len(m._metrics)} > "
                    f"{_base + _cap + 3}（回收未同步移除 child → 基数随轮换增长）")
            # 首轮组合已过窗口被回收：其时序必须从 registry 消失（不是留 0 值残骸）
            _stale = {"ip_bucket": "198.18.0.0/24", "hash_bucket": "00", "diag": "revoked"}
            assert _obs_registry.get_sample_value(
                "grape_runtime_credential_rejected_total", _stale) is None
        finally:
            for _k in list(rt._CRED_REJECT_METRIC_SERIES):
                rt._cred_metric_series_remove(_k)
            rt._CRED_REJECT_METRIC_SERIES.clear()
            monkeypatch.setattr(rt, "_CRED_REJECT_METRIC_LAST_PRUNE", 0.0)

    def test_stale_metric_series_recycled_after_window(self, monkeypatch):
        """第三轮复审 Minor：窗口内无事件的组合被回收，新组合重新拿到真实标签。

        修前 `_CRED_REJECT_METRIC_SERIES` 只增不删，长跑进程累计满上限后新组合永久
        折叠 overflow（指标侧对新事件失去定位能力）；修后旧组合过窗口即让位。
        """
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_SERIES", "1")
        monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_WINDOW", "60")
        rt._CRED_REJECT_METRIC_SERIES.clear()
        monkeypatch.setattr(rt, "_CRED_REJECT_METRIC_LAST_PRUNE", 0.0)
        try:
            assert rt._cred_metric_labels("1.1.1.1", "aa000000", "revoked",
                                          now_ts=1000) == ("1.1.1.0/24", "aa", "revoked")
            # 上限已满且旧组合仍在窗口内 → 只能折叠 overflow
            assert rt._cred_metric_labels("2.2.2.2", "bb000000", "unknown",
                                          now_ts=1000) == ("overflow", "overflow", "unknown")
            # 旧组合超过窗口无事件 → 回收让位，新组合重新获得真实标签（不再永久 overflow）
            assert rt._cred_metric_labels("2.2.2.2", "bb000000", "unknown",
                                          now_ts=1070) == ("2.2.2.0/24", "bb", "unknown")
            assert len(rt._CRED_REJECT_METRIC_SERIES) == 1
        finally:
            rt._CRED_REJECT_METRIC_SERIES.clear()
            monkeypatch.setattr(rt, "_CRED_REJECT_METRIC_LAST_PRUNE", 0.0)


class TestClientIpTrustBoundary:
    """第四轮复审 Minor：XFF 只在直连 peer 是受信反代时才采信。

    修前 `_client_ip` 无条件信任客户端自带的 XFF 首段 → 任意请求自带 `X-Forwarded-For`
    即可轮换 `ip_bucket`（配随机 `rta_` token 连 `hash_bucket` 一起换），是标签组合
    基数增长的实际放大器。
    """

    @staticmethod
    def _req(xff, peer):
        from types import SimpleNamespace
        return SimpleNamespace(
            headers={"X-Forwarded-For": xff} if xff else {},
            client=SimpleNamespace(host=peer))

    def test_untrusted_peer_discards_client_xff(self):
        """公网直连（peer 非受信反代）自带 XFF 一律丢弃 → 不能靠 XFF 轮换 ip_bucket。"""
        assert rt._client_ip(
            self._req("198.51.100.9, 203.0.113.8", "203.0.113.7")) == "203.0.113.7"
        assert rt._client_ip(self._req("1.2.3.4", "203.0.113.7")) == "203.0.113.7"

    def test_trusted_proxy_takes_rightmost_untrusted_hop(self):
        """受信反代（默认回环）前置：取最右非受信 hop——最左段可能是客户端伪造值。"""
        assert rt._client_ip(
            self._req("9.9.9.9, 198.51.100.9", "127.0.0.1")) == "198.51.100.9"
        assert rt._client_ip(self._req("198.51.100.9", "127.0.0.1")) == "198.51.100.9"
        # XFF 里夹着自己的受信反代（追加式）：逐跳跳过，仍取真实客户端
        assert rt._client_ip(
            self._req("198.51.100.9, 127.0.0.1", "127.0.0.1")) == "198.51.100.9"

    def test_non_ip_xff_entries_never_enter_key(self):
        """非 IP 字面量的 XFF 段一律丢弃；整段无效则回落直连 peer。"""
        assert rt._client_ip(
            self._req("<script>evil\n1.2.3.4", "127.0.0.1")) == "127.0.0.1"
        # 伪造段在左、受信反代追加的合法 hop 在右 → 取最右非受信 hop（真实客户端）
        assert rt._client_ip(
            self._req("<script>evil\n1.2.3.4, 198.51.100.9", "127.0.0.1")) == "198.51.100.9"

    def test_trusted_proxy_env_extends_trust_and_empty_disables_it(self, monkeypatch):
        """`TRUSTED_PROXY_IPS` 可配反代网段；显式置空 → 只认 TCP 对端。"""
        monkeypatch.setenv("TRUSTED_PROXY_IPS", "192.0.2.0/24")
        assert rt._client_ip(self._req("198.51.100.9", "192.0.2.7")) == "198.51.100.9"
        assert rt._client_ip(self._req("198.51.100.9", "203.0.113.7")) == "203.0.113.7"
        monkeypatch.setenv("TRUSTED_PROXY_IPS", "")
        assert rt._client_ip(self._req("198.51.100.9", "127.0.0.1")) == "127.0.0.1"

    def test_peer_not_ip_literal_never_borrows_xff(self):
        """peer 非 IP 字面量（TestClient 的 testclient）→ unknown，且不冒用 XFF。"""
        assert rt._client_ip(self._req("198.51.100.9", "testclient")) == "unknown"


class TestStateBounds:
    def test_state_keys_are_capped_and_oldest_evicted(self, monkeypatch):
        """未认证请求可构造无限 key：状态表按容量上限淘汰最旧，内存有界。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_KEYS", "3")
        for _i in range(10):
            rt._record_credential_rejection(f"203.0.113.{_i}", f"hash{_i:04d}", "unknown",
                                            now_ts=1000)
        assert len(rt._CRED_REJECT_STATE) <= 3

    def test_idle_keys_expire_after_window(self, monkeypatch):
        """超过窗口未再出现的 key 在新 key 到来时被清理。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_WINDOW", "10")
        rt._record_credential_rejection("1.2.3.4", "aaaaaaaa", "unknown", now_ts=0)
        rt._record_credential_rejection("5.6.7.8", "bbbbbbbb", "unknown", now_ts=100)
        assert ("1.2.3.4", "aaaaaaaa") not in rt._CRED_REJECT_STATE

    def test_single_key_deque_is_bounded(self, monkeypatch):
        """同一 key 高频拒绝时 deque 以阈值约束长度，不随次数无限增长。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_ALARM_THRESHOLD", "3")
        for _i in range(500):
            rt._record_credential_rejection("9.9.9.9", "deadbeef", "unknown", now_ts=1000)
        _st = rt._CRED_REJECT_STATE[("9.9.9.9", "deadbeef")]
        assert _st["events"].maxlen is not None
        assert len(_st["events"]) <= _st["events"].maxlen


class TestPruneAmortization:
    """复审 Minor②：`_prune_cred_reject_state` 不得每新建 key 就全表扫描一次。"""

    def test_prune_runs_at_most_once_per_interval(self, monkeypatch):
        """同一时间窗内连续新建 200 个 key 只做首轮对齐，不做逐 key 全表扫描。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_KEYS", "100000")
        rt._record_credential_rejection("198.51.100.1", "aa000001", "unknown", now_ts=1000)
        assert rt._CRED_REJECT_LAST_PRUNE == 1000, "空表首建时对齐摊还时间戳"
        for _i in range(200):
            rt._record_credential_rejection(f"198.18.0.{_i}", f"{_i:08d}", "unknown", now_ts=1001)
        assert rt._CRED_REJECT_LAST_PRUNE == 1000, "未到间隔：不再触发全表淘汰（O(N) 不随请求数放大）"
        assert len(rt._CRED_REJECT_STATE) == 201

    def test_prune_resumes_after_interval(self, monkeypatch):
        """超过 interval 后新 key 恢复淘汰（过期 key 被清掉）。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_KEYS", "100000")
        rt._record_credential_rejection("203.0.113.1", "aa000001", "unknown", now_ts=1000)
        rt._record_credential_rejection("203.0.113.2", "aa000002", "unknown", now_ts=1200)
        assert rt._CRED_REJECT_LAST_PRUNE == 1200
        assert ("203.0.113.1", "aa000001") not in rt._CRED_REJECT_STATE, "空闲超窗口的 key 必须被清"

    def test_capacity_limit_still_prunes_immediately(self, monkeypatch):
        """容量达上限时不受摊还间隔约束（内存上限不因摊还而失守）。"""
        monkeypatch.setenv("RUNTIME_CRED_REJECT_MAX_KEYS", "3")
        for _i in range(50):
            rt._record_credential_rejection("192.0.2.9", f"{_i:08d}", "unknown", now_ts=1000)
        assert len(rt._CRED_REJECT_STATE) <= 3


class TestRejectQueryBudget:
    """复审 Minor①：401 路径对同一 hash 只查一次凭据行（不再 3× 读、不重复持锁）。"""

    @staticmethod
    def _count_sql(fn):
        """用 sqlite3 trace 回调统计请求期间真正执行的 SQL（真值，不靠 mock 假设）。"""
        seen = []

        def _trace(stmt):
            seen.append(stmt)

        db.set_trace_callback(_trace)
        try:
            seen.clear()
            fn()
        finally:
            db.set_trace_callback(None)
        return seen

    def test_revoked_credential_lookup_happens_once(self, api_client):
        cid, _rids, _name = _seed_credential("revoked")
        try:
            def _call():
                resp = api_client.post(
                    "/api/runtime/register",
                    json={"device_name": "worker-3878",
                          "runtimes": [{"name": "opencode", "version": "1.0"}]},
                    headers={"Authorization": f"Bearer {TOKEN}"})
                assert resp.status_code == 401

            seen = self._count_sql(_call)
            cred_selects = [s for s in seen
                            if "SELECT" in s.upper() and "token_hash" in s]
            assert len(cred_selects) == 1, cred_selects
            engine_selects = [s for s in seen
                              if "SELECT" in s.upper() and "agent_runtimes" in s]
            assert len(engine_selects) <= 1, "引擎行只在命中凭据时查一次"
        finally:
            _cleanup(cid)

    def test_unknown_token_skips_engine_lookup(self, api_client):
        """未知 token（抄错/已被物理删除）：只查一次凭据行，不再为诊断打第二次库。

        Issue #7375：row=None 追加**至多一次** insight 墓碑反查（撤销归因，
        索引点查）——凭据表自身的查询预算不变，仍恰好一次。
        """
        def _call():
            resp = api_client.post(
                "/api/runtime/register",
                json={"device_name": "mistryped", "runtimes": []},
                headers={"Authorization": "Bearer rta_3878_never_issued"})
            assert resp.status_code == 401

        seen = self._count_sql(_call)
        _low = [s.lower() for s in seen]
        cred_selects = [s for s, lo in zip(seen, _low)
                        if "select" in lo and "from runtime_credentials" in lo]
        tombstone_selects = [s for s, lo in zip(seen, _low)
                             if "select" in lo and "credential_tombstones" in lo]
        engine_selects = [s for s in seen
                          if "SELECT" in s.upper() and "agent_runtimes" in s]
        assert len(cred_selects) == 1, cred_selects
        assert len(tombstone_selects) <= 1, "墓碑反查至多一次（索引点查，#7375）"
        assert not engine_selects, "无凭据行时不得再查引擎行"

    def test_active_credential_single_lookup_and_no_reject_log(self, api_client, caplog):
        """active 凭据：一次查询即放行（查询不再因诊断而放大）。"""
        cid, _rids, _name = _seed_credential("active")
        try:
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                def _call():
                    resp = api_client.post(
                        "/api/runtime/register",
                        json={"device_name": "worker-3878",
                              "runtimes": [{"name": "opencode", "version": "1.0"}],
                              "local_skills": []},
                        headers={"Authorization": f"Bearer {TOKEN}"})
                    assert resp.status_code == 200, resp.text

                seen = self._count_sql(_call)
            cred_selects = [s for s in seen
                            if "SELECT" in s.upper() and "token_hash" in s]
            assert len(cred_selects) == 1, cred_selects
            assert not [r for r in caplog.records
                        if "runtime credential rejected:" in r.getMessage()]
        finally:
            _cleanup(cid)
