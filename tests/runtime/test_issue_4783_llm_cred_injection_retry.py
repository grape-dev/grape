"""Issue #4783: LLM 凭据注入 env_error 的 task_id 级诊断与有限重试。

覆盖验收两条路径：
- 「首次失败重试成功」→ 任务继续执行，不产生 failed；
- 「重试耗尽」→ 落到失败路径，每轮诊断保留。
另覆盖：诊断字段透传（client）、来源区分（repo/user 不重试）、
服务端 /env 异常分支的阶段/异常类型标注（源级守卫）。
"""
import asyncio

import pytest


# ─────────────────────── 1. 专用异常结构化诊断 ───────────────────────

def test_llm_credential_injection_error_fields():
    from src.domains.runtime.engine.dependency_check import LLMCredentialInjectionError
    err = LLMCredentialInjectionError(task_id="t_test00000000", stage="cred_select",
                                      source="env_error", cause="OperationalError")
    assert err.task_id == "t_test00000000"
    assert err.stage == "cred_select"
    assert err.source == "env_error"
    assert err.cause == "OperationalError"
    # 保留 llm_cred_missing 前缀（现有巡检规则按前缀匹配）
    assert str(err) == ("llm_cred_missing: source=env_error task=t_test00000000 "
                        "stage=cred_select cause=OperationalError")
    assert err.log_line() == str(err)


# ─────────────────────── 2. worker 侧重试（helper 行为级） ───────────────────────

class _FakeClient:
    """按脚本依次返回 get_task_env_full 结果，记录 fail 调用。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.failed = []

    async def get_task_env_full(self, task_id):
        self.calls += 1
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]

    async def fail(self, tid, hint):
        self.failed.append((tid, hint))


class _LogCollector:
    def __init__(self):
        self.lines = []

    async def __call__(self, stage, detail=""):
        self.lines.append((stage, detail))


def _missing_env(source, stage="cred_select", cause="OperationalError"):
    return {"llm_cred_missing": True, "llm_cred_source": source,
            "llm_cred_stage": stage, "llm_cred_cause": cause,
            "llm_cred_hint": "任务环境准备失败（LLM 凭据注入阶段），请查看平台日志后重试"}


def _ok_env():
    return {"_LLM_PROVIDER": "p", "_LLM_API_KEY": "k",
            "_LLM_BASE_URL": "b", "_LLM_MODEL": "m"}


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw
    monkeypatch.setattr(cw, "_LLM_CRED_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    yield cw


def test_env_error_retry_then_success(_no_backoff):
    """首次 env_error → 重试拉取成功：不 failed，attempts=2，首轮诊断留痕。"""
    cw = _no_backoff
    client = _FakeClient([_missing_env("env_error"), _ok_env()])
    logs = _LogCollector()
    task_env, attempts, diag = asyncio.run(
        cw._get_task_env_with_retry(client, "t1", logs))
    assert task_env.get("_LLM_API_KEY") == "k"
    assert not task_env.get("llm_cred_missing")
    assert attempts == 2 and client.calls == 2 and client.failed == []
    assert len(diag) == 1 and "source=env_error task=t1" in diag[0] \
        and "stage=cred_select" in diag[0] and "cause=OperationalError" in diag[0]
    # 重试日志可见（task_messages 留痕）
    assert any(s == "llm_cred_missing" and "retrying credential injection (1/2)" in d
               for s, d in logs.lines)


def test_env_error_retry_exhausted(_no_backoff):
    """重试耗尽：attempts=3（首试+2 重试），每轮诊断保留。"""
    cw = _no_backoff
    client = _FakeClient([_missing_env("env_error")])
    logs = _LogCollector()
    task_env, attempts, diag = asyncio.run(
        cw._get_task_env_with_retry(client, "t1", logs))
    assert task_env.get("llm_cred_missing")
    assert attempts == 3 and client.calls == 3
    assert len(diag) == 3  # 末轮失败也留痕
    assert [ln.split("attempt=")[1] for ln in diag] == ["1", "2", "3"]


def test_missing_repo_source_no_retry(_no_backoff):
    """source=repo（凭据确实未配置）非瞬时：不重试，attempts=1。"""
    cw = _no_backoff
    client = _FakeClient([_missing_env("repo")])
    logs = _LogCollector()
    task_env, attempts, diag = asyncio.run(
        cw._get_task_env_with_retry(client, "t1", logs))
    assert task_env.get("llm_cred_source") == "repo"
    assert attempts == 1 and client.calls == 1
    assert len(diag) == 1 and "source=repo" in diag[0]  # 末轮留痕，但不重试


def test_env_ok_no_retry(_no_backoff):
    """首试成功：attempts=1，无诊断。"""
    cw = _no_backoff
    client = _FakeClient([_ok_env()])
    logs = _LogCollector()
    task_env, attempts, diag = asyncio.run(
        cw._get_task_env_with_retry(client, "t1", logs))
    assert not task_env.get("llm_cred_missing")
    assert attempts == 1 and client.calls == 1 and diag == []


# ─────────────────────── 3. client 诊断字段透传 ───────────────────────

def test_get_task_env_full_passes_diag_fields():
    from src.domains.runtime.engine.client import RuntimeClient

    class _Stub:
        data = {"env": {"X": "1"},
                "llm_cred_missing": True, "llm_cred_source": "env_error",
                "llm_cred_stage": "scope_route", "llm_cred_cause": "TimeoutError",
                "llm_cred_hint": "hint"}

        async def _request(self, method, path, retries=0, body=None):
            return self.data

    out = asyncio.run(RuntimeClient.get_task_env_full(_Stub(), "t1"))
    assert out["llm_cred_missing"] is True
    assert out["llm_cred_source"] == "env_error"
    assert out["llm_cred_stage"] == "scope_route"
    assert out["llm_cred_cause"] == "TimeoutError"
    assert out["llm_cred_hint"] == "hint"


# ─────────────────────── 3b. QA 复审 Optional：/env 获取失败不再静默 ───────────────────────

def test_get_task_env_full_maps_fetch_failure_to_env_error():
    """[QA 复审 Optional] _request 重试耗尽返回 None：映射 llm_cred_missing(env_error)
    + stage=fetch_env + cause=http_<status>，worker 侧据此重试/显式失败。"""
    from src.domains.runtime.engine.client import RuntimeClient

    class _Stub:
        data = None
        last_http_error = {"status": 0, "text": ""}

        async def _request(self, method, path, retries=0, body=None):
            return self.data

    out = asyncio.run(RuntimeClient.get_task_env_full(_Stub(), "t1"))
    assert out["llm_cred_missing"] is True
    assert out["llm_cred_source"] == "env_error"
    assert out["llm_cred_stage"] == "fetch_env"
    assert out["llm_cred_cause"] == "http_0"
    assert out["llm_cred_hint"]


def test_fetch_env_error_enters_bounded_retry(_no_backoff):
    """client 获取失败（fetch_env/env_error）进入 worker 有限重试：成功后任务继续。"""
    cw = _no_backoff
    fetch_fail = {"llm_cred_missing": True, "llm_cred_source": "env_error",
                  "llm_cred_stage": "fetch_env", "llm_cred_cause": "http_0",
                  "llm_cred_hint": "任务环境获取失败（worker 侧 /env 请求失败），请查看平台日志后重试"}
    client = _FakeClient([fetch_fail, _ok_env()])
    logs = _LogCollector()
    task_env, attempts, diag = asyncio.run(
        cw._get_task_env_with_retry(client, "t1", logs))
    assert task_env.get("_LLM_API_KEY") == "k"
    assert attempts == 2 and client.calls == 2 and client.failed == []
    assert len(diag) == 1 and "stage=fetch_env" in diag[0] \
        and "cause=http_0" in diag[0]


# ─────────────────────── 4. 服务端 /env 源级守卫 ───────────────────────

def _routes_src() -> str:
    import inspect
    from src.domains.runtime.routes import runtime as routes_mod
    return inspect.getsource(routes_mod)


def _env_error_branch(src: str) -> str:
    """切出 /env 的 LLM 凭据异常分支（到函数末尾的裸 return 为止）。"""
    idx = src.find("task_env: env assembly failed")
    assert idx != -1, "task_env 的 LLM 凭据异常分支缺失"
    tail = src[idx:]
    end = tail.find('    return {"env": env}')
    return tail[: end if end != -1 else len(tail)]


def test_env_endpoint_annotates_stage_and_cause():
    src = _routes_src()
    branch = _env_error_branch(src)
    # 阶段标注 + 异常类型随响应下发（不含凭据明文/原始 message）
    assert "llm_cred_stage" in branch and "llm_cred_cause" in branch, \
        "异常分支必须下发注入阶段与异常类型（Issue #4783 诊断字段）"
    assert 'cause=type(_e).__name__' in src, "cause 只取异常类型名，不回显原始异常"
    for marker in ("runtime_lookup", "scope_route", "cred_select"):
        assert f'"{marker}"' in src, f"注入阶段标注 {marker} 缺失"
    # 专用异常接入（不被 catch-all 抹平；构造在 log 行之前，全文件断言）
    assert "LLMCredentialInjectionError" in src
    # 巡检前缀保留（经 LLMCredentialInjectionError.log_line 输出）
    assert "log.warning(_inj.log_line())" in branch


def test_env_error_diag_fields_no_plaintext_leak():
    """诊断字段只允许异常类型名/阶段枚举，不得携带原始异常 message 或凭据值。"""
    src = _routes_src()
    branch = _env_error_branch(src)
    for ln in branch.splitlines():
        if "llm_cred_hint" in ln:
            assert "_e" not in ln, f"用户可见提示回显了原始异常：{ln.strip()}"
        if "llm_cred_cause" in ln and "llm_cred_hint" not in ln:
            assert "str(_e)" not in ln and "{_e}" not in ln, \
                f"诊断字段回显了原始异常 message：{ln.strip()}"


# ─────────────────────── 5. worker 失败分支诊断（源级守卫） ───────────────────────

def test_cloud_worker_fail_branch_carries_diag():
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw
    src = inspect.getsource(cw._cloud_execute_task)
    idx = src.find('if task_env.get("llm_cred_missing"):')
    assert idx != -1, "缺 LLM 凭据拦截分支缺失"
    branch = src[idx: idx + 1600]
    # 保留既有前缀字段，追加 stage/cause/attempts
    assert "source=" in branch and "task=" in branch
    assert "stage=" in branch and "cause=" in branch and "attempts=" in branch
    # 每轮诊断随失败上报（重试耗尽保留每轮诊断）
    assert "attempt-diag" in branch
