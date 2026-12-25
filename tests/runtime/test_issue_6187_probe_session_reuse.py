"""Issue #6187：Hermes ACP 探针会话复用 / 固定 cwd / 降频回归测试。

背景：`_probe_hermes_acp_once` 旧实现每轮 `session/new`，Hermes 把每轮当真实
会话落库（`created_source='acp'`，约 164 条/天），会话列表/`messages_fts`/标题生成
被 `Friendly greeting*` 污染。修复（A+B+D）：

- A：首次 `session/new` 的 sessionId 持久化到 `<config_dir>/state/probe-session.json`
  （实例级：默认安装 ~/.grape，自定义 --dir 安装 <install>/etc），
  后续优先 `session/resume` 复用；失败/无 id → 回落 `session/new` 并写回；
- B：固定探针 cwd `<config_dir>/probe-workspace`（不可写才回落临时目录并在 finally 清理）；
- D：`_PROBE_INTERVAL` 缺省 600s → 1800s（`RUNTIME_PROBE_INTERVAL` 覆盖语义不变）。

测试 seam：fake ACP CLI（可执行脚本 + stdin/stdout JSON-RPC），逐请求落 sidecar 日志；
HOME 逐用例隔离到 tmp_path，状态文件/固定目录均落在用例沙箱内。
"""
import json
import os
import stat
import subprocess
import sys
import tempfile as _tempfile

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix",
                                reason="fake CLI 依赖 posix shebang 可执行脚本")

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# fake ACP CLI：把收到的请求按序写入 REQUEST_LOG，并按键值脚本化响应。
_FAKE_CLI_TEMPLATE = '''#!/usr/bin/env python3
import sys, json

REQUEST_LOG = {request_log!r}
RESUME_MODE = {resume_mode!r}
NEW_MODE = {new_mode!r}
STOP = {stop!r}
PERSISTED_ID = {persisted_id!r}
NEW_ID = {new_id!r}
PROMPT_FAIL_IDS = {prompt_fail_ids!r}

def send(o):
    sys.stdout.write(json.dumps(o))
    sys.stdout.write("\\n")
    sys.stdout.flush()

_log = open(REQUEST_LOG, "a")

for line in sys.stdin:
    try:
        msg = json.loads(line)
    except Exception:
        continue
    m = msg.get("method")
    _log.write(json.dumps({{"method": m, "id": msg.get("id"),
                            "params": msg.get("params")}}) + "\\n")
    _log.flush()
    if m == "initialize":
        send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"protocolVersion": 1}}}})
    elif m == "session/resume":
        if RESUME_MODE == "ok":
            # hermes 成功 resume：id 回放在 _meta.hermes.sessionProvenance.acpSessionId
            send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{
                "_meta": {{"hermes": {{"sessionProvenance": {{
                    "acpSessionId": PERSISTED_ID}}}}}}}}}})
        elif RESUME_MODE == "no_sid":
            # hermes 对未知 id 静默新建会话并返回不含 sessionId 的结果（不报错）
            send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{}}}})
        elif RESUME_MODE == "error":
            send({{"jsonrpc": "2.0", "id": msg["id"],
                   "error": {{"code": -32000, "message": "resume failed"}}}})
        # RESUME_MODE == "silent": 不回响应
    elif m == "session/new":
        if NEW_MODE == "ok":
            send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"sessionId": NEW_ID}}}})
        elif NEW_MODE == "missing_sid":
            send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"cwd": "/tmp"}}}})
        elif NEW_MODE == "error":
            send({{"jsonrpc": "2.0", "id": msg["id"],
                   "error": {{"code": -32000, "message": "session create failed"}}}})
    elif m == "session/prompt":
        sid = (msg.get("params") or {{}}).get("sessionId")
        if sid in PROMPT_FAIL_IDS:
            send({{"jsonrpc": "2.0", "id": msg["id"],
                   "error": {{"code": -32000,
                              "message": "Internal error [details=admitted_turn_failed]"}}}})
        else:
            send({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"stopReason": STOP}}}})
_log.close()
'''


def _make_fake_cli(tmp_path, *, request_log, resume_mode="ok", new_mode="ok",
                   stop="end_turn", persisted_id="s-persisted", new_id="s-new-1",
                   prompt_fail_ids=()):
    path = tmp_path / "fake-acp-cli-6187"
    path.write_text(_FAKE_CLI_TEMPLATE.format(
        request_log=str(request_log), resume_mode=resume_mode, new_mode=new_mode,
        stop=stop, persisted_id=persisted_id, new_id=new_id,
        prompt_fail_ids=tuple(prompt_fail_ids),
    ))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _read_requests(request_log):
    if not os.path.exists(request_log):
        return []
    with open(request_log, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _state_path(home):
    return os.path.join(str(home), ".grape", "state", "probe-session.json")


def _seed_state(home, cli_path, session_id):
    path = _state_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "sessions": {cli_path: {"sessionId": session_id}}}, f)
    return path


def _read_state(home):
    with open(_state_path(home), encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture()
def _isolated_home(tmp_path, monkeypatch):
    """HOME 隔离：状态文件与固定 cwd 都落在用例沙箱（不污染运行机家目录）。

    安装根/配置目录 override 一并清掉，路径推导只由 HOME 决定（实例口径的用例
    自行设置 RUNTIME_INSTALL_DIR）。
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("RUNTIME_INSTALL_DIR", raising=False)
    monkeypatch.delenv("GRAPE_WORKER_CONFIG_DIR", raising=False)
    monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
    monkeypatch.delenv("RUNTIME_ACP_PROBE_TIMEOUT", raising=False)
    return home


class TestProbeSessionReuse:
    """A：session/resume 复用优先、失败回落 session/new、持久化降级。"""

    def test_resume_reuses_persisted_session(self, tmp_path, _isolated_home):
        """持久化 id 存在且 resume 成功 → 不再发 session/new，prompt 用持久化 id。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, resume_mode="ok",
                             persisted_id="s-persisted")
        _seed_state(_isolated_home, cli, "s-persisted")

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result
        assert "session/resume" in result["output"]

        reqs = _read_requests(log)
        assert [r["method"] for r in reqs] == ["initialize", "session/resume", "session/prompt"]
        assert reqs[1]["params"]["sessionId"] == "s-persisted"
        assert reqs[1]["params"]["cwd"] == str(_isolated_home / ".grape" / "probe-workspace")
        assert reqs[-1]["params"]["sessionId"] == "s-persisted"
        assert reqs[-1]["params"]["prompt"] == [{"type": "text", "text": "hi"}]

    def test_resume_error_falls_back_to_new_and_persists(self, tmp_path, _isolated_home):
        """resume 报错 → 回落 session/new，并用新 id 覆盖持久化。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, resume_mode="error",
                             new_id="s-new-after-error")
        _seed_state(_isolated_home, cli, "s-stale")

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result

        methods = [r["method"] for r in _read_requests(log)]
        assert methods == ["initialize", "session/resume", "session/new", "session/prompt"]
        assert _read_state(_isolated_home)["sessions"][cli]["sessionId"] == "s-new-after-error"

    def test_stale_resume_prompt_failure_discards_bucket_and_retries_fresh(self, tmp_path, _isolated_home):
        """旧会话 resume 成功后 prompt 被拒（admitted_turn_failed）→ 删桶并重试 session/new。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, persisted_id="s-stale",
                             new_id="s-fresh", prompt_fail_ids=("s-stale",))
        _seed_state(_isolated_home, cli, "s-stale")
        assert ag._probe_session_id_save("/fake/hermes-other", "s-other") is True

        result = ag._probe_hermes_acp(cli)
        assert result["status"] == "ok", result
        assert "stale probe session reset" in result.get("output", "")

        reqs = _read_requests(log)
        assert [r["method"] for r in reqs] == [
            "initialize", "session/resume", "session/prompt",
            "initialize", "session/new", "session/prompt"]
        prompt_ids = [r["params"]["sessionId"] for r in reqs
                      if r["method"] == "session/prompt"]
        assert prompt_ids == ["s-stale", "s-fresh"]
        state = _read_state(_isolated_home)["sessions"]
        assert state[cli]["sessionId"] == "s-fresh"
        assert state["/fake/hermes-other"]["sessionId"] == "s-other"

    def test_fingerprint_tracks_referenced_credentials_not_unrelated_env(self, tmp_path, _isolated_home, monkeypatch):
        from src.domains.runtime.engine import agent as ag

        monkeypatch.delenv("HERMES_HOME", raising=False)
        home = _isolated_home / ".hermes"
        home.mkdir(parents=True)
        (home / "config.yaml").write_text("model:\n  key: ${PROBE_TEST_API_KEY}\n", encoding="utf-8")
        monkeypatch.setenv("PROBE_TEST_API_KEY", "key-one")
        fp1 = ag._probe_session_fingerprint("/fake/hermes")
        monkeypatch.setenv("UNRELATED_FLAG", "anything")
        assert ag._probe_session_fingerprint("/fake/hermes") == fp1
        monkeypatch.setenv("PROBE_TEST_API_KEY", "key-two")
        assert ag._probe_session_fingerprint("/fake/hermes") != fp1

    def test_fingerprint_change_skips_resume_and_rebuilds_bucket(self, tmp_path, _isolated_home):
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, persisted_id="s-old",
                             new_id="s-new-fp")
        _seed_state(_isolated_home, cli, "s-old")
        path = _state_path(_isolated_home)
        state = _read_state(_isolated_home)
        state["sessions"][cli]["fingerprint"] = "stale-fingerprint"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f)

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result
        assert [r["method"] for r in _read_requests(log)] == [
            "initialize", "session/new", "session/prompt"]
        entry = _read_state(_isolated_home)["sessions"][cli]
        assert entry["sessionId"] == "s-new-fp"
        assert entry["fingerprint"] == ag._probe_session_fingerprint(cli)

    def test_persistent_prompt_failure_with_matching_fingerprint_does_not_churn(self, tmp_path, _isolated_home):
        """模型整体不可用时，已匹配指纹的会话失败不应每轮再新建 Hermes 会话。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, persisted_id="s-same",
                             prompt_fail_ids=("s-same",))
        assert ag._probe_session_id_save(cli, "s-same") is True

        result = ag._probe_hermes_acp(cli)
        assert result["status"] == "fail"
        assert [r["method"] for r in _read_requests(log)] == [
            "initialize", "session/resume", "session/prompt"]
        assert _read_state(_isolated_home)["sessions"][cli]["sessionId"] == "s-same"

    def test_resume_without_session_id_falls_back_to_new(self, tmp_path, _isolated_home):
        """resume 无 error 但无 id（hermes 静默新建口径）→ 回落 new，不发 prompt 用陈旧 id。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, resume_mode="no_sid",
                             new_id="s-new-2")
        _seed_state(_isolated_home, cli, "s-stale")

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result

        reqs = _read_requests(log)
        assert [r["method"] for r in reqs] == [
            "initialize", "session/resume", "session/new", "session/prompt"]
        assert reqs[-1]["params"]["sessionId"] == "s-new-2"
        assert _read_state(_isolated_home)["sessions"][cli]["sessionId"] == "s-new-2"

    def test_no_persisted_session_creates_and_saves(self, tmp_path, _isolated_home):
        """首次探活（无持久化）：直接 session/new 并写回 id，下一轮可复用。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, new_id="s-first")
        assert not os.path.exists(_state_path(_isolated_home))

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result
        assert [r["method"] for r in _read_requests(log)] == [
            "initialize", "session/new", "session/prompt"]
        assert _read_state(_isolated_home)["sessions"][cli]["sessionId"] == "s-first"

        # 第二轮：同一 cli 走 resume 复用（不再新增会话行）
        log2 = tmp_path / "requests-2.jsonl"
        cli2 = _make_fake_cli(tmp_path, request_log=log2, persisted_id="s-first")
        # cli2 是新路径（状态分桶不同）→ 这里直接验证 resume 复用分支不新增 new
        _seed_state(_isolated_home, cli2, "s-first")
        assert ag._probe_hermes_acp_once(cli2)["status"] == "ok"
        assert "session/new" not in [r["method"] for r in _read_requests(log2)]

    def test_refusal_semantics_unchanged_on_reuse(self, tmp_path, _isolated_home):
        """复用路径下 stopReason=refusal 仍判 refused（探活判定语义不变）。"""
        from src.domains.runtime.engine import agent as ag

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, stop="refusal",
                             persisted_id="s-persisted")
        _seed_state(_isolated_home, cli, "s-persisted")

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "refused"
        assert result["error"] == ""


class TestProbeSessionStateDegradation:
    """持久化读写失败/文件损坏 → 静默降级为每轮 session/new，探活不失败。"""

    def test_corrupt_state_file_degrades_to_new(self, tmp_path, _isolated_home):
        from src.domains.runtime.engine import agent as ag

        path = _state_path(_isolated_home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("not-json{")

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, new_id="s-healed")
        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result
        # 损坏 → 不发 resume，走 new 并重建状态文件
        assert [r["method"] for r in _read_requests(log)] == [
            "initialize", "session/new", "session/prompt"]
        assert _read_state(_isolated_home)["sessions"][cli]["sessionId"] == "s-healed"

    def test_malformed_state_shape_degrades(self, tmp_path, _isolated_home):
        """顶层非 dict / sessions 非 dict / sessionId 非字符串 → 一律降级为空串。"""
        from src.domains.runtime.engine import agent as ag

        path = _state_path(_isolated_home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cli = "/fake/hermes"
        for payload in (["not-a-dict"], {"sessions": "nope"},
                        {"sessions": {cli: {"sessionId": 42}}},
                        {"sessions": {cli: "nope"}}):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            assert ag._probe_session_id_load(cli) == "", payload

    def test_unwritable_state_dir_degrades(self, tmp_path, _isolated_home):
        """家目录 .grape 被文件占位（makedirs 必失败）→ 读写静默失败，探活仍 ok。"""
        from src.domains.runtime.engine import agent as ag

        # 用同名文件占位，使 ~/.grape 无法成为目录
        with open(os.path.join(str(_isolated_home), ".grape"), "w", encoding="utf-8") as f:
            f.write("occupied")

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log, new_id="s-ro-home")
        assert ag._probe_session_id_load(cli) == ""
        assert ag._probe_session_id_save(cli, "s-x") is False

        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result
        assert [r["method"] for r in _read_requests(log)] == [
            "initialize", "session/new", "session/prompt"]

    def test_save_merges_other_cli_buckets(self, tmp_path, _isolated_home):
        """写回按 cli 分桶合并，不清掉其它引擎的持久化 id。"""
        from src.domains.runtime.engine import agent as ag

        _seed_state(_isolated_home, "/fake/hermes-a", "s-a")
        assert ag._probe_session_id_save("/fake/hermes-b", "s-b") is True
        buckets = _read_state(_isolated_home)["sessions"]
        assert buckets["/fake/hermes-a"]["sessionId"] == "s-a"
        assert buckets["/fake/hermes-b"]["sessionId"] == "s-b"
        assert ag._probe_session_id_load("/fake/hermes-a") == "s-a"
        assert ag._probe_session_id_load("/fake/hermes-b") == "s-b"


class TestProbeFixedWorkspace:
    """B：固定探针 cwd 替代 mkdtemp；正常路径不残留 <临时根>/hermes-probe-*。"""

    def test_fixed_workspace_used_and_kept(self, tmp_path, _isolated_home):
        import glob as _glob

        from src.domains.runtime.engine import agent as ag

        before = set(_glob.glob(os.path.join(_tempfile.gettempdir(), "hermes-probe-*")))
        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log)
        result = ag._probe_hermes_acp_once(cli)
        assert result["status"] == "ok", result

        fixed = str(_isolated_home / ".grape" / "probe-workspace")
        assert os.path.isdir(fixed)
        session_reqs = [r for r in _read_requests(log)
                        if r["method"] in ("session/new", "session/resume")]
        assert session_reqs, "探针未发出会话请求"
        for req in session_reqs:
            assert req["params"]["cwd"] == fixed
        # finally 不得删除固定目录（复用会话的 cwd 必须稳定）
        assert os.path.isdir(fixed)
        assert set(_glob.glob(os.path.join(_tempfile.gettempdir(), "hermes-probe-*"))) - before == set()

    def test_temp_cwd_fallback_is_cleaned(self, tmp_path, _isolated_home):
        """家目录不可写 → 回落 mkdtemp，且 finally 清理（不留 <临时根>/hermes-probe-*）。"""
        import glob as _glob

        from src.domains.runtime.engine import agent as ag

        with open(os.path.join(str(_isolated_home), ".grape"), "w", encoding="utf-8") as f:
            f.write("occupied")
        before = set(_glob.glob(os.path.join(_tempfile.gettempdir(), "hermes-probe-*")))

        log = tmp_path / "requests.jsonl"
        cli = _make_fake_cli(tmp_path, request_log=log)
        assert ag._probe_hermes_acp_once(cli)["status"] == "ok"

        session_req = [r for r in _read_requests(log)
                       if r["method"] == "session/new"][0]
        cwd = session_req["params"]["cwd"]
        assert cwd.startswith(os.path.join(_tempfile.gettempdir(), "hermes-probe-"))
        assert set(_glob.glob(os.path.join(_tempfile.gettempdir(), "hermes-probe-*"))) - before == set()


class TestProbeStateInstanceScope:
    """实例口径：探针状态文件与固定 cwd 按实例（安装根）限域。

    同机多实例共用 HOME 时，机器级路径会让它们串用同一条会话与同一个 cwd；不同
    HERMES_HOME 时第二实例每轮回落 session/new，降噪静默失效。路径由实例解析入口
    （os_adapter.config_dir）派生后，两实例同 HOME 也必须互不可见。
    """

    @staticmethod
    def _instance(tmp_path, name):
        """带 VERSION 的安装根——与安装包布局一致（否则配置目录回落家目录）。"""
        root = tmp_path / name
        root.mkdir()
        (root / "VERSION").write_text("test\n", encoding="utf-8")
        return str(root)

    def test_two_instances_same_home_use_distinct_paths(self, tmp_path, monkeypatch,
                                                        _isolated_home):
        from src.domains.runtime.engine import agent as ag

        inst_a = self._instance(tmp_path, "inst-a")
        inst_b = self._instance(tmp_path, "inst-b")

        monkeypatch.setenv("RUNTIME_INSTALL_DIR", inst_a)
        state_a = ag._probe_session_state_path()
        workspace_a = ag._probe_workspace_path()

        monkeypatch.setenv("RUNTIME_INSTALL_DIR", inst_b)
        state_b = ag._probe_session_state_path()
        workspace_b = ag._probe_workspace_path()

        assert state_a == os.path.join(inst_a, "etc", "state", "probe-session.json")
        assert workspace_a == os.path.join(inst_a, "etc", "probe-workspace")
        assert state_b == os.path.join(inst_b, "etc", "state", "probe-session.json")
        assert workspace_b == os.path.join(inst_b, "etc", "probe-workspace")
        assert state_a != state_b
        assert workspace_a != workspace_b
        # 两条路径都不再落在共用的家目录下
        assert not state_a.startswith(str(_isolated_home))
        assert not workspace_b.startswith(str(_isolated_home))

    def test_instances_do_not_read_each_others_session(self, tmp_path, monkeypatch,
                                                       _isolated_home):
        """A 写回的 sessionId 在 B 侧读不到（否则 B 会 resume 到 A 的会话）。"""
        from src.domains.runtime.engine import agent as ag

        inst_a = self._instance(tmp_path, "inst-a")
        inst_b = self._instance(tmp_path, "inst-b")
        cli_a = "/fake/hermes-a"
        cli_b = "/fake/hermes-b"

        monkeypatch.setenv("RUNTIME_INSTALL_DIR", inst_a)
        assert ag._probe_session_id_save(cli_a, "s-inst-a") is True

        monkeypatch.setenv("RUNTIME_INSTALL_DIR", inst_b)
        assert ag._probe_session_id_load(cli_a) == ""
        assert ag._probe_session_id_save(cli_b, "s-inst-b") is True

        # 回到 A：A 自己的会话不受 B 的写入影响
        monkeypatch.setenv("RUNTIME_INSTALL_DIR", inst_a)
        assert ag._probe_session_id_load(cli_a) == "s-inst-a"
        assert ag._probe_session_id_load(cli_b) == ""


class TestProbeIntervalDefault:
    """D：`_PROBE_INTERVAL` 缺省 1800s（共享常量），env 覆盖语义不变。"""

    def test_shared_constant_is_1800(self):
        from src.domains.runtime.engine.probe_defaults import (
            DEFAULT_PROBE_INTERVAL_SECONDS,
        )
        assert DEFAULT_PROBE_INTERVAL_SECONDS == 1800

    @staticmethod
    def _interval_in_subprocess(env_extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("RUNTIME_PROBE_INTERVAL", "RUNTIME_ACP_PROBE_TIMEOUT")}
        env["PYTHONPATH"] = os.pathsep.join(
            [SRC_DIR, env.get("PYTHONPATH", "")]).strip(os.pathsep)
        env.update(env_extra)
        proc = subprocess.run(
            [sys.executable, "-c",
             "import src.domains.runtime.engine.agent as a; print(a._PROBE_INTERVAL)"],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr[-2000:]
        return int(proc.stdout.strip().splitlines()[-1])

    def test_default_interval_is_1800(self):
        assert self._interval_in_subprocess({}) == 1800

    def test_env_override_still_wins(self):
        assert self._interval_in_subprocess({"RUNTIME_PROBE_INTERVAL": "42"}) == 42


class TestProbeIntervalSingleSource:
    """复审 F2：RUNTIME_PROBE_INTERVAL 解析收敛到 probe_defaults 单一函数，三面同源。

    此前 worker 侧（agent.py）导入期 ``int()`` 对非法值直接 ValueError，server 侧
    （routes/runtime.py）却回退打 warning，insight 循环（engine_probe.py）则不读 env。
    """

    @staticmethod
    def _run_in_subprocess(expr, env_extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("RUNTIME_PROBE_INTERVAL", "RUNTIME_ACP_PROBE_TIMEOUT")}
        env["PYTHONPATH"] = os.pathsep.join(
            [SRC_DIR, env.get("PYTHONPATH", "")]).strip(os.pathsep)
        env.update(env_extra)
        proc = subprocess.run(
            [sys.executable, "-c", expr],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr[-2000:]
        return proc.stdout.strip().splitlines()[-1]

    def test_resolver_default_and_override(self, monkeypatch):
        from src.domains.runtime.engine.probe_defaults import (
            resolve_probe_interval_seconds,
        )
        monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
        assert resolve_probe_interval_seconds() == 1800
        monkeypatch.setenv("RUNTIME_PROBE_INTERVAL", "42")
        assert resolve_probe_interval_seconds() == 42

    def test_resolver_invalid_falls_back_not_raises(self, monkeypatch):
        from src.domains.runtime.engine.probe_defaults import (
            resolve_probe_interval_seconds,
        )
        for bad in ("abc", "0", "-5", "86401"):
            monkeypatch.setenv("RUNTIME_PROBE_INTERVAL", bad)
            assert resolve_probe_interval_seconds() == 1800, bad

    def test_worker_import_survives_invalid_interval(self):
        """worker 侧不再因非法值在导入期崩溃（复审 F2 原缺陷）。"""
        out = self._run_in_subprocess(
            "import src.domains.runtime.engine.agent as a; print(a._PROBE_INTERVAL)",
            {"RUNTIME_PROBE_INTERVAL": "abc"})
        assert out == "1800"

    def test_insight_loop_honors_env_override(self):
        """insight 驱动此前不读 env（调频只达 2/3），现与 worker 同源。"""
        out = self._run_in_subprocess(
            "import src.domains.insight.observability.engine_probe as p; "
            "print(p._PROBE_INTERVAL)",
            {"RUNTIME_PROBE_INTERVAL": "42"})
        assert out == "42"

    def test_fresh_window_derives_from_same_interval(self, monkeypatch):
        import src.domains.runtime.routes.runtime as rt
        monkeypatch.setenv("RUNTIME_PROBE_INTERVAL", "42")
        monkeypatch.delenv("RUNTIME_PROBE_FRESH_WINDOW", raising=False)
        assert rt._resolve_probe_fresh_window() == 84