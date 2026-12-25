"""Devbox 沙箱对象必须带上 provider 配置 id，否则台账行无归属。

``grape_t_cloud_sandboxes.provider_id`` 由沙箱状态上报写入，而认领容量闸
（``cloud_sandboxes_capacity_count``）、僵尸箱回收、吊销级联与平台列改名跟随
都按这列定位 Provider。建箱对象漏这枚 id 时上报值为 0，台账行落成空串，
Provider 的 ``max_sandboxes`` 永远数不到自己在跑的箱。
"""
from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxProvider

PROVIDER_ID = "3f9c1a52-0000-4000-8000-000000000001"


class _FakeSandboxes:
    def connect(self, sandbox_id):
        return object()


class _FakeClient:
    sandboxes = _FakeSandboxes()


def _provider() -> DevBoxProvider:
    provider = DevBoxProvider(config={"name": "devbox-demo",
                                      "api_url": "https://sandbox.example.invalid",
                                      "api_key": "key",
                                      "provider_id": PROVIDER_ID})
    # 建箱对象只读配置、不触碰 SDK：桩掉客户端，测试不依赖 devbox 包安装。
    provider._devbox_client = _FakeClient()
    return provider


def test_create_sandbox_carries_provider_config_id():
    reports = []
    sandbox = _provider().create_sandbox(
        issue_id="issue-1", repo_key="example-org/demo",
        state_reporter=lambda **kw: reports.append(kw))
    assert sandbox.provider_id == PROVIDER_ID
    sandbox._report_state(state="creating")
    assert reports[-1]["provider_id"] == PROVIDER_ID


def test_connect_sandbox_carries_provider_config_id():
    sandbox = _provider().connect_sandbox("sandbox-1", issue_id="issue-1")
    assert sandbox.provider_id == PROVIDER_ID

def test_state_reporter_async_branch_forwards_provider_id():
    """异步直连分支与 threadsafe 分支同口径：上报必须带 provider_id。"""
    import inspect

    from src.domains.runtime.engine import cloud_worker

    src = inspect.getsource(cloud_worker)
    start = src.index("task_obj = loop.create_task(")
    branch = src[start:src.index("_pending_state_reports.add(task_obj)", start)]
    assert "provider_id=coerce_provider_id(provider_id)" in branch, \
        "async 直连上报漏传 provider_id 会让台账行永久失去 provider 归属"
