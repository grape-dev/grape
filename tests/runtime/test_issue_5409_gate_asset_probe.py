"""Issue #5409（复审）：复用 probe_gate_entry 单一探测原语的 Makefile 目标校验与回退。

背景：旧实现仅凭 `Makefile` 存在即下发 `make lint`/`make test`，未校验目标存在，
Makefile 空目标仓库会得到不可执行命令并短路 check-all/check-arch 回退。修复后
探测统一复用基线 `repogit.probe_gate_entry`：校验 `lint`/`test` 目标存在，缺失则
回退 `scripts/check-all.sh` / `scripts/check-arch.py` / `scripts/check-flyway.sh`。
"""
from __future__ import annotations

from src.domains.runtime.engine import repogit

RK = "gitcode:owner/repo"
SHA = "a" * 40


def _reader(contents):
    def _read(repo_key, ref, rel_path, token=""):
        return contents.get(rel_path)
    return _read


def test_makefile_target_present_emits_make(monkeypatch):
    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _reader({
        "Makefile": "help: ## x\n\ntest: ## run\n\tpytest\n\nlint: ## lint\n\tpython -m x\n",
    }))
    out = repogit.probe_gate_entry(RK, SHA)
    assert out["found"] is True
    assert out["commands"] == ["make test"]
    assert out["detail"] == "makefile_target"


def test_empty_makefile_falls_back_to_check_arch(monkeypatch):
    """空 Makefile 目标（无 lint/test）→ 不下发 make，回退 check-arch.py。"""
    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _reader({
        "Makefile": "help: ## only help\n\techo hi\n",
        "scripts/check-arch.py": "# arch guard\n",
    }))
    out = repogit.probe_gate_entry(RK, SHA)
    assert out["found"] is True
    assert "make lint" not in out["commands"]
    assert "make test" not in out["commands"]
    assert out["commands"] == ["python3 scripts/check-arch.py"]
    assert out["detail"] == "fallback_scripts"


def test_empty_makefile_composes_check_all_and_check_arch(monkeypatch):
    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _reader({
        "Makefile": "help:\n\techo hi\n",
        "scripts/check-all.sh": "#!/bin/sh\n",
        "scripts/check-arch.py": "# arch\n",
    }))
    out = repogit.probe_gate_entry(RK, SHA)
    assert out["commands"] == [
        "bash scripts/check-all.sh", "python3 scripts/check-arch.py"]
    assert out["command"] == "bash scripts/check-all.sh && python3 scripts/check-arch.py"


def test_empty_makefile_falls_back_to_flyway(monkeypatch):
    """VOD-Project 形态：空 Makefile + 仅 check-flyway.sh → 执行该脚本。"""
    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _reader({
        "Makefile": "help:\n\techo hi\n",
        "scripts/check-flyway.sh": "#!/bin/sh\n",
    }))
    out = repogit.probe_gate_entry(RK, SHA)
    assert out["found"] is True
    assert out["commands"] == ["bash scripts/check-flyway.sh"]


def test_empty_makefile_without_fallback_degrades(monkeypatch):
    monkeypatch.setattr(repogit, "read_file_at_ref_via_api", _reader({
        "Makefile": "help:\n\techo hi\n",
    }))
    out = repogit.probe_gate_entry(RK, SHA)
    assert out["found"] is False
    assert out["commands"] == []
    assert out["detail"] == "not_found"