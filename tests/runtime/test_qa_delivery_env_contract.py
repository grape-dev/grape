"""Issue #4423：QA 交付环境装配契约（可导入 / 四键齐全 / 两路径同源 / 读写对称 / 降级留痕）。

背景：#1954 声称的「direct 与 worker 一致」从未落地——``direct_executor`` 在函数体内
``from ...agent import _build_qa_delivery_env``，而被导入的函数全仓不存在，100% ImportError
被 ``except Exception`` 吞成一条 WARNING；``GRAPE_DELIVERY_SHA`` 全仓无写入点，交付基线
门禁只剩 ``no_delivery_sha`` 的 degraded 告警。本测件把下列口径固化为 CI 契约：

1. 单点实现可导入（``repogit._build_qa_delivery_env``）；
2. 产出 ``GRAPE_CASE_DIR`` / ``GRAPE_DELIVERY_REF`` / ``GRAPE_DELIVERY_SHA`` /
   ``GRAPE_DELIVERY_WORKSPACE`` 四键，出入参口径正确且幂等；
3. direct 与 worker 两条路径 import 的是**同一函数对象**（顶层符号导入，
   ``tests/test_import_symbol_integrity.py`` 可直接覆盖缺失）；
4. ``GRAPE_DELIVERY_SHA`` 读写对称（repogit 有写入点、direct_executor 有读取点）；
5. ``no_delivery_sha`` 在任务级（``agent_tasks.errors`` 诊断槽）显式留痕，不再只是日志；
6. 装配失败走 ERROR + 结构化指标 ``qa_delivery_env_build_failed``。

跑法（仓库根目录）：``PYTHONPATH=. python -m pytest -q tests/runtime/test_qa_delivery_env_contract.py``
"""
import inspect
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

ISSUE = 4423
WT_DIR = os.path.join(os.sep, "tmp", "grape-ws", "issues", str(ISSUE), "qa")
PRODUCER_WT = os.path.join(os.sep, "tmp", "grape-ws", "issues", str(ISSUE), "coding")
DELIVERY_SHA = "0123456789abcdef0123456789abcdef01234567"
REPO_KEY = "gitcode:acme/qa-delivery-env"

QA_DELIVERY_ENV_KEYS = (
    "GRAPE_CASE_DIR",
    "GRAPE_DELIVERY_REF",
    "GRAPE_DELIVERY_SHA",
    "GRAPE_DELIVERY_WORKSPACE",
)


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _error_lines(src: str, needle: str) -> list:
    """返回含 needle 且以 log.error 记录的行（失败定级断言用）。"""
    return [ln for ln in src.splitlines() if needle in ln and "log.error" in ln]


# ---------------------------------------------------------------- 单点实现


def test_build_qa_delivery_env_is_importable():
    """① 契约单测的第一条：函数存在且可导入（原缺陷 100% ImportError 的直接防线）。"""
    from src.domains.runtime.engine.repogit import _build_qa_delivery_env

    assert callable(_build_qa_delivery_env)


def test_build_qa_delivery_env_emits_four_keys():
    """② 四键齐全且口径正确：CASE_DIR=被检工区、REF=交付分支、SHA=被检 sha、WORKSPACE=产出方工区。"""
    from src.domains.runtime.engine.repogit import _build_qa_delivery_env

    out = _build_qa_delivery_env(
        {}, REPO_KEY, ISSUE, WT_DIR,
        token="", delivery_info={"sha": DELIVERY_SHA, "aligned": True, "reason": "aligned"})

    assert set(out) == set(QA_DELIVERY_ENV_KEYS), f"四键口径不符：{sorted(out)}"
    assert out["GRAPE_CASE_DIR"] == WT_DIR
    assert out["GRAPE_DELIVERY_REF"] == f"feat/issue-{ISSUE}"
    assert out["GRAPE_DELIVERY_SHA"] == DELIVERY_SHA
    assert out["GRAPE_DELIVERY_WORKSPACE"] == PRODUCER_WT


def test_build_qa_delivery_env_is_idempotent_and_respects_explicit_env():
    """② 幂等：以自身产出再调用一次，四键不变（两路径重复装配不漂移）。"""
    from src.domains.runtime.engine.repogit import _build_qa_delivery_env

    info = {"sha": DELIVERY_SHA, "reason": "aligned"}
    first = _build_qa_delivery_env({}, REPO_KEY, ISSUE, WT_DIR, delivery_info=info)
    second = _build_qa_delivery_env(dict(first), REPO_KEY, ISSUE, WT_DIR, delivery_info=info)
    assert second == first

    # 显式 env 覆盖优先（派发侧手工指定时不被装配覆盖）
    override = _build_qa_delivery_env(
        {"GRAPE_DELIVERY_REF": "refs/heads/release"},
        REPO_KEY, ISSUE, WT_DIR, delivery_info=info)
    assert override["GRAPE_DELIVERY_REF"] == "refs/heads/release"


def test_direct_and_worker_import_the_same_implementation():
    """③ 两条路径同源：import 到的必须是 repogit 的同一个函数对象（不是副本、不是属性访问）。"""
    from src.domains.runtime.engine import agent, direct_executor, repogit

    shared = repogit._build_qa_delivery_env
    assert direct_executor._build_qa_delivery_env is shared, \
        "direct 路径未顶层导入 repogit._build_qa_delivery_env（#3414 门禁覆盖不到属性访问）"
    assert agent._build_qa_delivery_env is shared, \
        "worker 路径未顶层导入 repogit._build_qa_delivery_env"

    direct_src = inspect.getsource(direct_executor._execute_agent_inner)
    worker_src = inspect.getsource(agent._execute_task_impl)
    for label, body in (("direct", direct_src), ("worker", worker_src)):
        assert "_build_qa_delivery_env(" in body, f"{label} 路径未调用单点装配实现"
        # 旧缺陷形态：函数体内 from ...agent import <不存在的符号>（100% ImportError）
        assert not re.search(
            r"from\s+src\.domains\.runtime\.engine\.agent\s+import\s+_build_qa_delivery_env",
            body), f"{label} 路径仍在函数体内 import agent._build_qa_delivery_env"
        assert _error_lines(body, "build QA delivery env failed"), \
            f"{label} 路径装配失败未定级为 ERROR（不得只留 WARNING）"


def test_worker_worktree_receives_delivery_context():
    """③ worker 建树段必须与 direct 同口径传 delivery_branch/delivery_info（否则只补 env 仍是半截）。"""
    from src.domains.runtime.engine import agent

    worker_src = inspect.getsource(agent._execute_task_impl)
    assert "delivery_branch=" in worker_src, "worker 建树未传 delivery_branch"
    assert "delivery_info=" in worker_src, "worker 建树未传 delivery_info"


# ---------------------------------------------------------------- 读写对称


def test_delivery_sha_has_write_point_and_read_point():
    """④ 读写对称：repogit 写入 GRAPE_DELIVERY_SHA，direct_executor 读取同一键兜底门禁。"""
    repogit_src = _read(os.path.join("src", "domains", "runtime", "engine", "repogit.py"))
    direct_src = _read(os.path.join("src", "domains", "runtime", "engine", "direct_executor.py"))

    assert re.search(r"\"GRAPE_DELIVERY_SHA\"\s*:", repogit_src), \
        "repogit 交付段没有 GRAPE_DELIVERY_SHA 写入点"
    assert re.search(r"\.get\(\"GRAPE_DELIVERY_SHA\"", direct_src), \
        "direct_executor 的交付基线门禁没有 GRAPE_DELIVERY_SHA 读取点"


# ---------------------------------------------------------------- 降级留痕


def test_no_delivery_sha_is_recorded_at_task_level(monkeypatch):
    """⑤ no_delivery_sha 由日志告警升为任务级显式记录（agent_tasks.errors 诊断槽）。"""
    from src.domains.runtime.engine import repogit, service

    calls = []
    monkeypatch.setattr(service, "_persist_task_diagnostic",
                        lambda tid, entry: calls.append((tid, entry)), raising=True)

    out = repogit._build_qa_delivery_env(
        {}, REPO_KEY, ISSUE, WT_DIR, token="",
        delivery_info={"reason": "no_delivery_sha"}, task_id="t_qa_4423")

    assert out["GRAPE_DELIVERY_SHA"] == ""
    assert out["GRAPE_CASE_DIR"] == WT_DIR  # 无 sha 也必须照常产出其余三键
    assert calls, "no_delivery_sha 必须在任务级留痕，不得只写日志"
    tid, entry = calls[0]
    assert tid == "t_qa_4423"
    assert entry["error_code"] == "no_delivery_sha"
    assert entry.get("diagnostic") is True
    assert entry.get("delivery_reason") == "no_delivery_sha"


def test_aligned_delivery_does_not_write_degraded_record(monkeypatch):
    """⑤ 反向断言：sha 已解析时不得写降级诊断（避免噪声淹没真正降级）。"""
    from src.domains.runtime.engine import repogit, service

    calls = []
    monkeypatch.setattr(service, "_persist_task_diagnostic",
                        lambda tid, entry: calls.append((tid, entry)), raising=True)

    repogit._build_qa_delivery_env(
        {}, REPO_KEY, ISSUE, WT_DIR,
        delivery_info={"sha": DELIVERY_SHA, "reason": "aligned"}, task_id="t_qa_ok")

    assert calls == []


# ---------------------------------------------------------------- 指标与定级


def test_build_failure_metric_exists_and_counts():
    """⑥ 结构化指标 qa_delivery_env_build_failed 存在且可计数（收敛判据：清零后不再增长）。"""
    from src.domains.insight import observability as obs
    from src.domains.runtime.engine import repogit

    assert obs.QA_DELIVERY_ENV_BUILD_FAILED_METRIC == "grape_qa_delivery_env_build_failed_total"
    assert callable(repogit.record_qa_delivery_env_build_failed)

    counter = obs.QA_DELIVERY_ENV_BUILD_FAILED.labels(agent_type="qa")
    before = counter._value.get()
    repogit.record_qa_delivery_env_build_failed("qa")
    assert counter._value.get() == before + 1


def test_callers_emit_metric_on_build_failure():
    """⑥ 两路径装配失败分支都必须打指标（只 ERROR 日志不足以做 24h 收敛对账）。"""
    from src.domains.runtime.engine import agent, direct_executor

    for label, body in (
        ("direct", inspect.getsource(direct_executor._execute_agent_inner)),
        ("worker", inspect.getsource(agent._execute_task_impl)),
    ):
        assert "record_qa_delivery_env_build_failed(" in body, \
            f"{label} 路径装配失败未打 qa_delivery_env_build_failed 指标"