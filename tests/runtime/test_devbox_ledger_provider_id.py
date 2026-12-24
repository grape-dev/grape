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
    import inspect

    from src.domains.runtime.engine import cloud_worker

    src = inspect.getsource(cloud_worker)
    start = src.index("task_obj = loop.create_task(")
    branch = src[start:src.index("_pending_state_reports.add(task_obj)", start)]
    assert "provider_id=coerce_provider_id(provider_id)" in branch, \
        "async 直连上报漏传 provider_id 会让台账行永久失去 provider 归属"
