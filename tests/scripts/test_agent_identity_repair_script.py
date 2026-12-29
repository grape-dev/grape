import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "agent_identity_repair.py"


def _module():
    spec = importlib.util.spec_from_file_location("agent_identity_repair_cli", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_inventory_prints_repos(monkeypatch, capsys):
    import src.domains.mgmt.user.repo_manager as rm
    monkeypatch.setattr(rm, "inventory_owner_fallback_repos",
                        lambda provider: [{"repo_key": f"{provider}:acme/demo"}])
    monkeypatch.setattr(sys, "argv", ["agent_identity_repair.py", "inventory", "--provider", "gitcode"])
    assert _module().main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"provider": "gitcode", "repos": [{"repo_key": "gitcode:acme/demo"}]}


def test_cli_blocked_prints_blocked_repos(monkeypatch, capsys):
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "get_path_b_blocked_repos",
                        lambda provider: [{"repo_key": f"{provider}:acme/demo",
                                           "reason": "invite_failed"}])
    monkeypatch.setattr(sys, "argv", ["agent_identity_repair.py", "blocked", "--provider", "gitcode"])
    assert _module().main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["blocked_repos"][0]["reason"] == "invite_failed"


def test_cli_repair_dry_run_default_and_actor_passthrough(monkeypatch, capsys):
    import src.domains.mgmt.user.repo_manager as rm
    calls = []
    monkeypatch.setattr(rm, "repair_owner_fallback_repos",
                        lambda provider, **kw: calls.append((provider, kw)) or {
                            "mode": "dry-run", "fallback": []})
    monkeypatch.setattr(sys, "argv", ["agent_identity_repair.py", "repair", "--provider", "gitee"])
    assert _module().main() == 0
    assert calls == [("gitee", {"dry_run": True, "actor_user_id": ""})]
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"


def test_cli_repair_execute_requires_actor(monkeypatch):
    import pytest
    monkeypatch.setattr(sys, "argv", ["agent_identity_repair.py", "repair", "--provider", "gitcode", "--execute"])
    with pytest.raises(SystemExit) as ei:
        _module().main()
    assert ei.value.code == 2


def test_cli_repair_execute_starts_batch_and_waits_for_completion(monkeypatch, capsys):
    import src.domains.mgmt.user.repo_manager as rm
    started = []
    monkeypatch.setattr(rm, "start_repair_owner_fallback_repos",
                        lambda provider, **kw: started.append((provider, kw)) or {
                            "accepted": True, "started": True,
                            "provider": provider, "batch_id": "repair-gitcode-1"})
    states = iter([
        {"status": "running", "batch_id": "repair-gitcode-1"},
        {"status": "completed", "batch_id": "repair-gitcode-1",
         "result": {"repaired": [{"repo_key": "gitcode:acme/demo"}]}},
    ])
    monkeypatch.setattr(rm, "get_repair_batch_state", lambda provider: next(states))
    monkeypatch.setattr(sys, "argv", ["agent_identity_repair.py", "repair",
                                      "--provider", "gitcode", "--execute",
                                      "--actor-user-id", "42", "--poll-interval", "0"])
    assert _module().main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "execute"
    assert out["batch"]["status"] == "completed"
    assert started == [("gitcode", {"actor_user_id": "42"})]
