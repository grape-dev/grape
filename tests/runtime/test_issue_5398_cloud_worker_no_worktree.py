"""Issue #5398：云沙箱（88-sandbox）PR 订阅 QA 任务无仓库 worktree。

背景：CubeSandbox 只物化 Skill/Knowledge，不提供 git worktree，因此 PR 订阅 QA 的
「HEAD 检出 + scripts/run-checks.sh 复跑」门禁不可执行。修复后：

1. `cloud_worker._degrade_delivery_head_check_for_no_worktree` 按平台能力
   （adapter `materializes_repo`）判定，仅未物化仓库的平台显式写入降级标记
   `GRAPE_DELIVERY_HEAD_CHECK=degraded` 与 `GRAPE_DELIVERY_ALTERNATIVE_KIND=api_only`；
   devbox 建箱期真克隆仓库，保持门禁复跑，不降级。
2. `_cloud_execute_task` 上报观测行
   `delivery_head_check: degraded kind=api_only head=<sha> reason=no_worktree`。
3. prompt builder 的 QA 锚点增加云沙箱无 worktree 的降级分支（含 `api_only`
   替代读取形态、覆盖上方检出/复跑要求、要求记录被审 head sha）。

跑法：``python3 -m pytest -q tests/runtime/test_issue_5398_cloud_worker_no_worktree.py``
"""
from __future__ import annotations


from src.domains.runtime.engine import cloud_worker as cw
from src.domains.runtime.engine import repogit
from src.kernel import prompt_builder


def test_degrade_helper_marks_cubesandbox_and_returns_head_sha():
    task = {"sandbox_provider": "cubesandbox", "runtime_type": "cloud"}
    env = {"GRAPE_REVIEW_HEAD_SHA": "a" * 40}
    head_sha = cw._degrade_delivery_head_check_for_no_worktree(task, env)
    assert head_sha == "a" * 40
    assert env[repogit.DELIVERY_HEAD_CHECK_ENV] == repogit.DELIVERY_HEAD_CHECK_DEGRADED_NO_WORKTREE
    assert env[repogit.DELIVERY_ALTERNATIVE_KIND_ENV] == repogit.DELIVERY_ALT_API_ONLY


def test_degrade_helper_keeps_devbox_rerunning_checks():
    task = {"sandbox_provider": "devbox", "runtime_type": "cloud"}
    env = {"GRAPE_REVIEW_HEAD_SHA": "b" * 40}
    head_sha = cw._degrade_delivery_head_check_for_no_worktree(task, env)
    assert head_sha is None
    assert repogit.DELIVERY_HEAD_CHECK_ENV not in env
    assert repogit.DELIVERY_ALTERNATIVE_KIND_ENV not in env


def test_degrade_helper_resolves_platform_from_runtime_info():
    task = {"runtime_type": "cloud", "runtime_info": {"platform": "devbox"}}
    env = {}
    assert cw._degrade_delivery_head_check_for_no_worktree(task, env) is None
    assert repogit.DELIVERY_HEAD_CHECK_ENV not in env


def test_degrade_helper_does_not_override_existing_stronger_marker():
    task = {"sandbox_provider": "cubesandbox"}
    env = {
        "GRAPE_REVIEW_HEAD_SHA": "c" * 40,
        repogit.DELIVERY_HEAD_CHECK_ENV: repogit.DELIVERY_HEAD_CHECK_DEGRADED_UNVERIFIED,
        repogit.DELIVERY_DEGRADED_REASON_ENV: "pr_query_failed: timeout",
    }
    head_sha = cw._degrade_delivery_head_check_for_no_worktree(task, env)
    assert head_sha is None
    assert env[repogit.DELIVERY_HEAD_CHECK_ENV] == repogit.DELIVERY_HEAD_CHECK_DEGRADED_UNVERIFIED
    assert repogit.DELIVERY_ALTERNATIVE_KIND_ENV not in env
    assert env[repogit.DELIVERY_DEGRADED_REASON_ENV] == "pr_query_failed: timeout"


def test_degrade_helper_empty_head_sha_is_degraded():
    task = {"sandbox_provider": "cubesandbox"}
    env = {}
    head_sha = cw._degrade_delivery_head_check_for_no_worktree(task, env)
    assert head_sha == ""
    assert env[repogit.DELIVERY_HEAD_CHECK_ENV] == "degraded"
    assert env[repogit.DELIVERY_ALTERNATIVE_KIND_ENV] == "api_only"


def test_degrade_observation_line_is_stable():
    assert cw._delivery_head_check_degrade_line("d" * 40) == (
        "degraded kind=api_only head=" + "d" * 40 + " reason=no_worktree")
    assert cw._delivery_head_check_degrade_line("") == (
        "degraded kind=api_only head=- reason=no_worktree")


def test_prompt_builder_has_cloud_no_worktree_branch(monkeypatch):
    """QA 事件构建出的 prompt 里必须带自举/降级段；非 QA 事件不带。

    断言落点是构建产物本身（写进 prompt 的文本），不是源码行。
    """
    monkeypatch.setenv("GRAPE_DELIVERY_HEAD_CHECK", "degraded")
    evt = {"payload": {"issue": {"number": 1, "title": "t", "body": "b"}},
           "repo_key": "gitcode:org/repo", "source": "gitcode",
           "event_type": "issue", "repository": "org/repo", "number": 1}
    qa_prompt = prompt_builder.build_devops_agent_prompt(
        evt, [], "", [], agent_type="qa")
    for marker in ("`GRAPE_DELIVERY_HEAD_CHECK=degraded`",
                   "try to bootstrap a materialized repo first",
                   "grape git clone --depth 1 https://gitcode.com/org/repo.git .",
                   "self-healed checkout after degradation",
                   'The following degraded branches apply only when bootstrap fails',
                   "the conclusion must record the reviewed head sha"):
        assert marker in qa_prompt, f"QA prompt 缺降级段标记: {marker}"
    assert "复跑门禁" not in qa_prompt
    coding_prompt = prompt_builder.build_devops_agent_prompt(
        evt, [], "", [], agent_type="coding")
    assert "try to bootstrap a materialized repo first" not in coding_prompt, \
        "降级段是 QA 专属，不得写入 coding prompt"


# ---- Issue #5398 F7/F8 整改回归（12-08 用户裁定动手修） ----

def test_provider_materializes_repo_uses_unfiltered_registry(monkeypatch):
    """F7 单源：能力读取走 get_adapter_unfiltered（不过滤下架平台），不再 importlib 直连。"""
    import importlib
    from src.domains.runtime.agents.sandbox import backends as _bk

    # 下架只影响可选面：#6237 之后 devbox 默认已注册，这里显式压回下架态，
    # 验证 unfiltered 仍能取到（能力事实不随本机开关变）。
    try:
        monkeypatch.setenv("GRAPESANDBOX_DISABLED_PLATFORMS", "devbox")
        # 注册表按进程缓存（lru_cache maxsize=1），改 env 后要显式重建才看得到下架态。
        _bk.reload_registries()
        assert _bk.get_adapter("devbox") is None
        adapter = _bk.get_adapter_unfiltered("devbox")
        assert adapter is not None
        assert getattr(adapter, "materializes_repo", None) is True
        assert cw._provider_materializes_repo("devbox") is True
    finally:
        # 下架态不能漏给后续用例（缓存跨用例存活）。
        monkeypatch.delenv("GRAPESANDBOX_DISABLED_PLATFORMS", raising=False)
        _bk.reload_registries()
    # 下架不影响能力事实：判定函数给出的仍是平台能力事实（上面已按行为断言）


def test_task_cloud_platform_normalizes_str_provider_id(monkeypatch):
    """F7：runtime_info.provider_id 字符串形态也能解析（int 键归一，不再落空误降级）。"""
    monkeypatch.setattr(cw, "_provider_configs", {"3": {"platform": "devbox"}, 3: {"platform": "devbox"}})
    task = {"runtime_type": "cloud", "runtime_info": {"provider_id": "3"}}
    assert cw._task_cloud_platform(task) == "devbox"
    task2 = {"runtime_type": "cloud", "runtime_info": {"provider_id": 3}}
    assert cw._task_cloud_platform(task2) == "devbox"


def test_manifest_drift_face6_flags_missing_materializes_repo():
    """F8/N1：drift 对账面 6——漏声明 materializes_repo 的云 adapter 必须被判漂移。

    N1 回归：面 6 曾落在循环外用泄漏变量、只校验最后一个 adapter——本用例故意
    放两个 fake，第一个（非末位）漏声明，断言它必须被抓，单元素列表测不出该缺口。
    """
    import scripts.sandbox_manifest_drift as _drift
    collect_drift = _drift.collect_drift
    class _Missing:
        platform = "fakecloud_a"
        MANIFEST = {"platform": "fakecloud_a", "display_name": "A", "priority": 1,
                    "capabilities": []}
        # 故意不声明 materializes_repo
        is_cloud = True

    class _Declared:
        platform = "fakecloud_b"
        MANIFEST = {"platform": "fakecloud_b", "display_name": "B", "priority": 1,
                    "capabilities": []}
        materializes_repo = True
        is_cloud = True

    original = _drift.cloud_adapters
    try:
        _drift.cloud_adapters = lambda: [
            (_Missing(), _Missing, type("MA", (), {})),
            (_Declared(), _Declared, type("MB", (), {})),
        ]
        problems = collect_drift()
        assert any("materializes_repo 未声明" in p and "fakecloud_a" in p for p in problems), \
            "非末位 adapter 漏声明未被面 6 抓到（N1 循环泄漏回归）"
        # fake 未带 display_name/priority 类属性，面 1/2 会各报两条与本题无关的漂移——
        # 只断言 fakecloud_b 不在 materializes_repo 相关发现里。
        assert not any("fakecloud_b" in p for p in problems if "materializes_repo" in p)
    finally:
        _drift.cloud_adapters = original

