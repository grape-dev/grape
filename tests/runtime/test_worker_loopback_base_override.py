

def test_loopback_business_base_is_overridden():
    from src.domains.runtime.engine.agent import _apply_local_worker_base_override

    env = {"GRAPE_SERVER_URL": "http://127.0.0.1",
           "RUNTIME_SERVER_URL": "http://198.51.100.10"}
    task = {"server_url": "http://198.51.100.10"}
    _apply_local_worker_base_override(env, task, "http://198.51.100.10")
    assert env["GRAPE_SERVER_URL"] == "http://198.51.100.10"
    assert env["RUNTIME_SERVER_URL"] == "http://198.51.100.10"


def test_explicit_business_base_is_preserved():
    from src.domains.runtime.engine.agent import _apply_local_worker_base_override

    env = {"GRAPE_SERVER_URL": "https://grape.example.com",
           "RUNTIME_SERVER_URL": "http://198.51.100.10"}
    task = {"server_url": "http://198.51.100.10"}
    _apply_local_worker_base_override(env, task, "http://198.51.100.10")
    assert env["GRAPE_SERVER_URL"] == "https://grape.example.com"
