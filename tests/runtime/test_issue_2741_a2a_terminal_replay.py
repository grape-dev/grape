"""Issue #2741：failed/cancelled 终态不再永久占用 A2A 幂等键。

覆盖：
- 同键 failed / cancelled 事件无 force/queue → 默认重派，旧事件 superseded 留痕；
- force=true 命中 failed 键 → 重派并补 superseded 留痕；
- queue=true 命中 failed 键 → 入队重派（不返回旧 failed 事件）；
- 重派链：重派进行中重复同键请求返回最新尝试，不重复派发；
- GET /api/a2a/status 输出 replayable / suggested_idempotency_key / reason；
- completed / running 既有幂等行为不回退。

测试 seam：`/api/a2a` HTTP 响应 + events 表行（公开行为）。
"""
from tests.runtime._a2a_guard_support import A2AGuardTestBase


class TestA2ATerminalReplay2741(A2AGuardTestBase):

    def _setup(self):
        client = super()._setup()
        # Issue #2741：新基线要求 coding 池存在启用引擎，否则派发前置校验会把首条
        # running 事件直接判 failed，覆盖测试控制的终态。补一个 online + coding 引擎。
        import uuid
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
                "owner_name, status) VALUES (?,?,?, 'global', 'tester', 'active')",
                ("g" + uuid.uuid4().hex, "c-2741-" + uuid.uuid4().hex[:6],
                 "guard-dev"))
            _cid = c.lastrowid
            _rid = int(uuid.uuid4().int % 1000000) + 7000
            c.execute(
                "INSERT INTO agent_runtimes (id, name, status, healthy, installed, "
                "credential_id, last_seen_at, busy_slots, max_concurrent, probe_status) "
                "VALUES (?,?, 'online', 1, 1, ?, datetime('now'), 0, 4, 'ok')",
                (_rid, f"opencode-2741-{_rid}", _cid))
            c.execute(
                "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
                "VALUES (?, 'coding', 4, 1)", (_rid,))
            db.commit()
        return client

    def _body(self, *, key, agent="coding", issue_number="5", force=False, queue=False):
        body = {
            "agent": agent,
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": issue_number,
                "pr_number": "",
                "context": f"Issue #2741 terminal replay test key={key}",
            },
        }
        if key is not None:
            body["idempotency_key"] = key
        if force:
            body["force"] = True
        if queue:
            body["queue"] = True
        return body

    def _post(self, client, body):
        return client.post("/api/a2a", json=body)

    def _event(self, seq):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT seq, status, payload, result, idempotency_key FROM events WHERE seq=?",
                (seq,)).fetchone()
        return row

    def _event_count(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            return db.cursor().execute(
                "SELECT COUNT(*) FROM events WHERE event_type='a2a_event'"
                " AND repo_key LIKE 'gitcode:owner/repo%'").fetchone()[0]

    def _fail(self, seq, status="failed"):
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(seq, status, result=f"{status} 终态：测试构造")

    def _status(self, client, key):
        return client.get(
            "/api/a2a/status",
            params={"repository": "owner/repo", "issue_number": "5",
                    "idempotency_key": key}).json()

    # ── M1 默认重派 ──────────────────────────────────────────────

    def test_failed_key_default_replay_marks_old_superseded(self):
        client = self._setup()
        r1 = self._post(client, self._body(key="issue-5-a2a-coding-r1"))
        seq1 = r1.json()["seq"]
        assert seq1 > 0, r1.text
        self._fail(seq1)

        r2 = self._post(client, self._body(key="issue-5-a2a-coding-r1"))
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2.get("seq", 0) > 0 and j2.get("seq") != seq1, j2
        # handoff_result 可能是 "ok"（派发成功）或 "rejected"（测试环境 base SHA 不可解析）；
        # 重派决策本身已由新 seq + superseded 留痕验证，不依赖派发下游成败。
        assert not j2.get("idempotent"), "failed 键默认应重派而非返回旧事件"
        assert self._event_count() == 2, "默认重派应新增一条事件"

        old = self._event(seq1)
        assert old[1] == "superseded", old
        import json
        payload = json.loads(old[2] or "{}")
        assert int(payload.get("superseded_by_seq") or 0) == j2["seq"], payload
        assert "superseded" in (old[3] or ""), old

    def test_cancelled_key_default_replay(self):
        client = self._setup()
        r1 = self._post(client, self._body(key="issue-5-a2a-coding-c1"))
        seq1 = r1.json()["seq"]
        self._fail(seq1, status="cancelled")

        r2 = self._post(client, self._body(key="issue-5-a2a-coding-c1"))
        j2 = r2.json()
        assert j2.get("seq", 0) > 0 and j2.get("seq") != seq1, j2
        assert self._event(seq1)[1] == "superseded"
        assert self._event_count() == 2

    def test_replay_in_flight_returns_latest_attempt(self):
        client = self._setup()
        r1 = self._post(client, self._body(key="issue-5-a2a-coding-chain"))
        seq1 = r1.json()["seq"]
        self._fail(seq1)

        r2 = self._post(client, self._body(key="issue-5-a2a-coding-chain"))
        seq2 = r2.json()["seq"]
        assert seq2 != seq1
        # 测试环境无真实 git repo，base SHA 闸门会把重派事件判 failed；
        # 手动恢复为 running 以模拟真实派发成功后的在跑状态。
        from src.kernel.session_manager import db as _chain_db, db_lock as _chain_lock
        with _chain_lock:
            _chain_db.cursor().execute(
                "UPDATE events SET status='running', result='' WHERE seq=?", (seq2,))
            _chain_db.commit()

        r3 = self._post(client, self._body(key="issue-5-a2a-coding-chain"))
        assert r3.status_code == 200, r3.text
        j3 = r3.json()
        assert j3.get("idempotent") is True, j3
        assert j3.get("seq") == seq2, "重派链应返回最新一次尝试，而非再次派发"
        assert self._event_count() == 2

        s = self._status(client, "issue-5-a2a-coding-chain")
        assert s.get("replayable") is False, "重派已在进行中，status 不应再报可重派"
        assert s.get("suggested_idempotency_key") == "", s

    # ── M2 force / queue ────────────────────────────────────────

    def test_force_on_failed_key_marks_old_superseded(self):
        client = self._setup()
        r1 = self._post(client, self._body(key="issue-5-a2a-coding-f1"))
        seq1 = r1.json()["seq"]
        self._fail(seq1)

        r2 = self._post(client, self._body(key="issue-5-a2a-coding-f1", force=True))
        j2 = r2.json()
        assert j2.get("seq", 0) > 0 and j2.get("seq") != seq1, j2
        # handoff_result 同上：测试环境 base SHA 不可解析时为 "rejected"，
        # force 重派决策由新 seq + superseded 留痕验证。
        assert self._event_count() == 2
        assert self._event(seq1)[1] == "superseded", "force 重派必须补 superseded 留痕"

    def test_queue_on_failed_key_enqueues_replay(self):
        client = self._setup()
        r1 = self._post(client, self._body(key="issue-5-a2a-coding-q1"))
        seq1 = r1.json()["seq"]
        self._fail(seq1)

        r2 = self._post(client, self._body(key="issue-5-a2a-coding-q1", queue=True))
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2.get("queued") is True, "queue=true 命中 failed 键应入队重派"
        assert j2.get("handoff_result") == "ok", j2
        qseq = int(j2.get("queue_seq") or j2.get("seq") or 0)
        assert qseq > 0 and qseq != seq1, j2
        assert self._event_count() == 2, "queue 重派应落一条新的排队/派发事件"
        # 测试环境 base SHA 不可解析时派发会落 failed，真实环境为 queued/running/dispatched
        assert self._event(qseq)[1] in ("queued", "running", "dispatched", "failed"), self._event(qseq)
        assert self._event(seq1)[1] == "superseded"

    # ── M3 status 建议键 ───────────────────────────────────────

    def test_status_reports_replayable_and_suggested_key(self):
        client = self._setup()
        key = "issue-5-a2a-coding-s1"
        r1 = self._post(client, self._body(key=key))
        seq1 = r1.json()["seq"]
        self._fail(seq1)

        s = self._status(client, key)
        assert s.get("found") is True, s
        assert s.get("replayable") is True, s
        assert s.get("suggested_idempotency_key"), s
        assert s.get("suggested_idempotency_key") != key, s
        assert s.get("reason"), s

    def test_status_completed_not_replayable(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event, update_event_complete
        key = "issue-5-a2a-coding-s2"
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "status test"},
            status="completed", idempotency_key=key)
        assert seq1 > 0, seq1
        update_event_complete(seq1, "completed", result="done")

        s = self._status(client, key)
        assert s.get("replayable") is False, s
        assert s.get("reason"), s

    # ── 回归：completed / running 不回退 ───────────────────────

    def test_completed_key_no_force_returns_existing(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event, update_event_complete
        key = "issue-5-a2a-coding-r1"
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "首轮"},
            status="completed", idempotency_key=key)
        assert seq1 > 0, seq1
        update_event_complete(seq1, "completed", result="首轮完成")

        r2 = self._post(client, self._body(key=key))
        j2 = r2.json()
        assert j2.get("idempotent") is True, j2
        assert j2.get("seq") == seq1, j2
        assert self._event_count() == 1

    def test_running_key_still_returns_existing(self):
        client = self._setup()
        from src.domains.runtime.event_store import append_event
        key = "issue-5-a2a-coding-run"
        # 用 append_event 直建 running 事件，绕过派发路径的 base SHA 闸门
        # （测试环境无真实 git repo，POST 派发会被 target_base_sha_unresolved 判 failed）
        seq1 = append_event(
            repo_key="gitcode:owner/repo", event_type="a2a_event", title="A2A: coding",
            issue_id="#5", source="a2a", agent_type="coding",
            summary="A2A: → coding",
            payload={"issue_number": "5", "context": "running"},
            status="running", idempotency_key=key)
        assert seq1 > 0, seq1

        r2 = self._post(client, self._body(key=key))
        j2 = r2.json()
        assert j2.get("idempotent") is True, j2
        assert j2.get("seq") == seq1, j2
        assert j2.get("existing_status") == "running", j2
        assert j2.get("replayable") is False, j2
        assert self._event_count() == 1

    # ── Sp1：event_store 直接落库同键分流（IntegrityError 回退路径）──

    def _direct_append(self, key, status):
        from src.domains.runtime import event_store
        return event_store.append_event(
            "gitcode:owner/repo", "a2a_event", title=f"direct {status}",
            issue_id="#5", agent_type="coding", source="a2a",
            summary="direct append same-key test", payload={"issue_number": 5},
            status=status, result=f"{status} terminal", idempotency_key=key)

    def test_append_event_direct_same_key_failed_retries_new_key(self):
        self._setup()
        key = "issue-5-direct-failed-r1"
        seq1 = self._direct_append(key, "failed")
        assert seq1 > 0, seq1

        seq2 = self._direct_append(key, "failed")
        assert seq2 > 0 and seq2 != seq1, (seq1, seq2)
        from src.domains.runtime import event_store
        hit = event_store.find_event_by_idempotency_key("gitcode:owner/repo", key)
        assert hit and hit["seq"] == seq1, hit
        row = self._event(seq2)
        assert row is not None and row[4] and row[4] != key, row

    def test_append_event_direct_same_key_completed_is_idempotent(self):
        """A14：completed 默认不纳入可重派（REPLAYABLE_EVENT_STATUSES 不含 completed）。

        同键 completed 直写 → 撞唯一索引返回已存在事件 seq 的负值（幂等），
        保持旧调用方幂等语义；仅 force=true 时才放行重派。
        """
        self._setup()
        key = "issue-5-direct-completed-r1"
        seq1 = self._direct_append(key, "completed")
        assert seq1 > 0

        again = self._direct_append(key, "completed")
        # A14: completed 不可重派 → 撞键返回负值（已存在事件 seq 的负值）
        assert again < 0 and abs(again) == seq1, (seq1, again)