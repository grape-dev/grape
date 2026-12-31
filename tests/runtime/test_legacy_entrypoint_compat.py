from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEGACY_MODULE = "src.runtime.agent"
CANONICAL_MODULE = "src.domains.runtime.engine.agent"
LEGACY_ENTRY_SRC = ROOT / "packaging" / "legacy-entry-src" / "runtime"


def test_start_worker_template_uses_canonical_module():
    exec_lines = [ln for ln in (ROOT / "scripts" / "start-worker.sh").read_text().splitlines()
                  if ln.startswith("exec ") and "-m src." in ln]
    assert exec_lines, "start-worker.sh 必须 exec 一个模块入口"
    assert all(CANONICAL_MODULE in ln for ln in exec_lines), exec_lines
    assert not any(LEGACY_MODULE in ln for ln in exec_lines), exec_lines


def test_install_worker_targets_canonical_module():
    text = (ROOT / "scripts/install-worker.sh").read_text()
    assert f'WORKER_MODULE="{CANONICAL_MODULE}"' in text


def test_worker_package_ships_canonical_entry():
    text = (ROOT / "src/kernel/worker_package.py").read_text()
    assert '"src/domains/runtime/engine/"' in text, "worker 包必须包含 canonical 引擎入口"


def test_repo_tree_has_no_legacy_runtime_package():
    assert not (ROOT / "src" / "runtime").exists()


def test_worker_package_injects_the_legacy_entry_shim():
    from src.kernel import worker_package as wp

    members = dict(wp.legacy_entry_members())
    assert set(members) == {
        "src/runtime/__init__.py",
        "src/runtime/agent.py",
        "src/runtime/cloud_worker.py",
        "src/lock.py",
    }, sorted(members)
    for arc, fp in members.items():
        assert Path(fp).is_file(), f"{arc} 缺源文件"
    assert not [i for i in wp.MANIFEST if i.startswith("src/runtime")]


def test_legacy_shim_only_forwards_to_canonical_modules():
    agent = (LEGACY_ENTRY_SRC / "agent.py").read_text()
    cloud = (LEGACY_ENTRY_SRC / "cloud_worker.py").read_text()
    assert f'CANONICAL_MODULE = "{CANONICAL_MODULE}"' in agent
    assert 'CANONICAL_MODULE = "src.domains.runtime.engine.cloud_worker"' in cloud
    for text in (agent, cloud):
        assert 'runpy.run_module(CANONICAL_MODULE, run_name="__main__")' in text
        assert "asyncio.run(" not in text


def test_packaging_fails_closed_when_the_shim_source_is_missing(monkeypatch, tmp_path):
    import pytest

    from src.kernel import worker_package as wp

    monkeypatch.setattr(wp, "LEGACY_ENTRY_SRC", str(tmp_path))
    with pytest.raises(RuntimeError, match="legacy 入口 shim 源缺失"):
        wp.require_legacy_entry_members()