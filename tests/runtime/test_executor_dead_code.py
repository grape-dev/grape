import inspect


def test_hermes_local_always_acp():
    from src.domains.runtime.agents.executor import get_backend
    b = get_backend("hermes")
    assert callable(getattr(b, "acp_backend", None))


def test_executor_no_dead_hermes_iso_home():
    from src.domains.runtime.agents import executor
    src = inspect.getsource(executor)
    assert 'backend.name == "hermes"' not in src, \
        "executor 残留 hermes 名字分支（iso-home 死代码，hermes 恒走 ACP 不可达）"
    assert "hermes-iso" not in src, "iso-home 死代码目录前缀应一并删除"
