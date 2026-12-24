"""Worker 自退役只能命中自己的 unit，SSH 会话里的 sshd.service 不得被退役。"""
from src.domains.runtime.engine import worker_retire


def test_cgroup_sshd_is_not_a_worker_unit(tmp_path):
    cg = tmp_path / "cgroup"
    cg.write_text("0::/system.slice/sshd.service\n", encoding="utf-8")
    assert worker_retire._unit_from_cgroup(str(cg)) == ""


def test_cgroup_prefers_worker_unit_over_sshd(tmp_path):
    cg = tmp_path / "cgroup"
    cg.write_text(
        "0::/system.slice/sshd.service\n"
        "1::/system.slice/sandbox-worker-abcd1234.service\n",
        encoding="utf-8")
    assert worker_retire._unit_from_cgroup(str(cg)) == "sandbox-worker-abcd1234.service"


def test_retire_refuses_non_worker_unit(monkeypatch):
    monkeypatch.setattr(worker_retire, "resolve_unit_name", lambda: "sshd.service")
    assert worker_retire.retire_unit("test") is False
