import importlib.util
import pathlib
import sys

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "smoke_chat_submit.py"


def _load():
    spec = importlib.util.spec_from_file_location("smoke_chat_submit", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mod():
    return _load()


@pytest.fixture()
def env_ready(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-secret")
    monkeypatch.setenv("DEVOPS_DB_HOST", "127.0.0.1")
    monkeypatch.setattr(_delete_target := _load(), "_delete", lambda url, t, to: 200, raising=False)
    monkeypatch.setattr(_delete_target.time, "sleep", lambda s: None)
    return monkeypatch


def test_ok_when_200_and_task_id(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")
    calls = []

    def fake_post(url, payload, token, timeout):
        calls.append(url)
        if url.endswith("/api/chat/conversations"):
            return 200, {"conversation_id": "smoke-conv"}
        if url.endswith("/api/chat/submit"):
            return 200, {"task_id": "chat_abc", "conversation_id": "smoke-conv", "message_id": 7}
        return 200, {"recalled": True}

    env_ready.setattr(mod, "_post", fake_post)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_OK and out["result"] == "ok"
    assert out["task_id"] == "chat_abc" and out["recalled"] is True
    assert calls[0].endswith("/api/chat/conversations")
    assert calls[1].endswith("/api/chat/submit") and "/api/chat/messages/7/recall" in calls[2]
    assert out["conversation_created"] is True


def test_fail_on_500(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")
    def fake_post(url, payload, token, timeout):
        if url.endswith("/api/chat/conversations"):
            return 200, {"conversation_id": "smoke-conv"}
        return 500, {"detail": "boom"}

    env_ready.setattr(mod, "_post", fake_post)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_FAIL and out["result"] == "fail"
    assert out["submit_status"] == 500


def test_fail_when_task_id_missing(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")
    def fake_post(url, payload, token, timeout):
        if url.endswith("/api/chat/conversations"):
            return 200, {"conversation_id": "smoke-conv"}
        return 200, {"conversation_id": "c1"}

    env_ready.setattr(mod, "_post", fake_post)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_FAIL and out["result"] == "fail"


def test_skip_without_jwt_secret(mod, monkeypatch):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setattr(mod, "_load_env_file", lambda path: None)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_SKIP and out["result"] == "skip"


def test_skip_when_network_down(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")

    def boom(url, payload, token, timeout):
        raise ConnectionRefusedError(111, "refused")

    env_ready.setattr(mod, "_post", boom)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_SKIP and out["result"] == "skip"


def test_no_recall_flag_skips_recall(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")
    seen = []

    def fake_post(url, payload, token, timeout):
        seen.append(url)
        if url.endswith("/api/chat/conversations"):
            return 200, {"conversation_id": "smoke-conv"}
        return 200, {"task_id": "chat_x", "conversation_id": "smoke-conv", "message_id": 9}

    env_ready.setattr(mod, "_post", fake_post)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", False, 5)
    assert code == mod.EXIT_OK and len(seen) == 2, "关掉 recall 时只应有建会话 + 提交两次请求"

def test_retries_warmup_401_then_ok(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")
    env_ready.setattr(mod.time, "sleep", lambda s: None)
    seq = [(401, {"detail": "expired"}), (401, {"detail": "expired"}),
           (200, {"task_id": "chat_ok", "conversation_id": "c1", "message_id": 11})]

    def fake_post(url, payload, token, timeout):
        if url.endswith("/api/chat/conversations"):
            return 200, {"conversation_id": "smoke-conv"}
        if url.endswith("/api/chat/submit"):
            return seq.pop(0)
        return 200, {"recalled": True}

    env_ready.setattr(mod, "_post", fake_post)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_OK and out["task_id"] == "chat_ok"
    assert out.get("submit_retries") == 2


def test_persistent_401_still_fails(mod, env_ready):
    env_ready.setattr(mod, "_mint_token", lambda account, timeout: "tok")
    env_ready.setattr(mod.time, "sleep", lambda s: None)
    def fake_post(url, payload, token, timeout):
        if url.endswith("/api/chat/conversations"):
            return 200, {"conversation_id": "smoke-conv"}
        return 401, {"detail": "expired"}

    env_ready.setattr(mod, "_post", fake_post)
    code, out = mod.check("http://127.0.0.1:38081", "songspace", "smoke", True, 5)
    assert code == mod.EXIT_FAIL and out["submit_status"] == 401
