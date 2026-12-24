import os
from pathlib import Path

import pytest
import yaml

from src.domains.runtime.agents.sandbox.bootstrap import _AUDIT_LOG_SPEC

COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "docker-compose.yml"
DATA_DIR = "/app/data"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _mounts(spec: dict) -> dict:
    out = {}
    for entry in spec.get("volumes") or []:
        parts = str(entry).split(":")
        out[parts[1]] = parts[0]
    return out


def _app_services() -> dict:
    out = {}
    for name, spec in (_compose().get("services") or {}).items():
        env = [str(e) for e in (spec.get("environment") or [])]
        if any(e.startswith("GRAPE_PROCESS_ROLE=") for e in env):
            out[name] = _mounts(spec)
    return out


def _audit_dirs() -> set:
    return {os.path.dirname(default) for _cs_key, default in _AUDIT_LOG_SPEC.values()}


@pytest.mark.parametrize("audit_dir", sorted(_audit_dirs()))
def test_audit_default_dir_mounted_in_every_app_service(audit_dir):
    services = _app_services()
    assert services, "未识别到应用容器——GRAPE_PROCESS_ROLE 口径变化时本断言失去意义"
    for name, mounts in services.items():
        assert audit_dir in mounts, (
            f"{name} 未挂载 {audit_dir}：写侧写进容器本地盘，读侧父目录不存在，"
            f"/admin/sandbox/audit/* 恒 503 log_unreadable")


@pytest.mark.parametrize("audit_dir", sorted(_audit_dirs()))
def test_audit_dir_on_its_own_named_volume(audit_dir):
    services = _app_services()
    doc = _compose()
    declared = doc.get("volumes") or {}
    sources = {name: mounts[audit_dir] for name, mounts in services.items()
               if audit_dir in mounts}
    assert set(sources) == set(services), (
        f"{audit_dir} 未挂载到全部应用容器：{sorted(set(services) - set(sources))}")
    assert len(set(sources.values())) == 1, f"{audit_dir} 各容器卷源不一致：{sources}"

    source = sources[next(iter(sources))]
    assert source in declared, f"{source} 未在顶层 volumes 声明，compose up 直接失败"
    data_sources = {mounts.get(DATA_DIR) for mounts in services.values()}
    assert source not in data_sources, (
        f"{audit_dir} 复用数据卷 {source}：审计 JSONL 落进数据卷根")
