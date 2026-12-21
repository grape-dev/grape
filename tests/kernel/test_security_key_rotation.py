"""Grape 内置安全密钥轮换组件 + CLI 的行为测试。

测试统一用临时 security.json + 固定 now，覆盖：轮换/宽限/prune、首轮基线、
enabled/env-only 跳过、非法配置不落盘、dry-run、原子写/备份、多域、CLI 与调度器；
以及 mode 未声明/非法保护、single_host、shared leader 锁/两阶段传播/pending 恢复。
"""
from __future__ import annotations

import contextlib
import copy
import errno
import io
import json
import os
import stat
import subprocess
import sys
import time

import pytest

from src.kernel import security_config as sc
from src.kernel import security_rotation as rot

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(ROOT, "scripts", "rotate_security_keys.py")
NOW = "2026-01-01T00:00:00Z"

JWT_OLD_SECRET = "j-old-" + "a" * 34
JWT_CUR_SECRET = "j-cur-" + "b" * 34
ADMIN_OLD_SECRET = "a-old-" + "c" * 34
ADMIN_CUR_SECRET = "a-cur-" + "d" * 34
LLM_OLD_SECRET = "b-old-" + "e" * 34
LLM_CUR_SECRET = "b-cur-" + "f" * 34
JWT_POOL = f"j_old:{JWT_OLD_SECRET},j_cur:{JWT_CUR_SECRET}"
ADMIN_POOL = f"a_old:{ADMIN_OLD_SECRET},a_cur:{ADMIN_CUR_SECRET}"
LLM_POOL = f"b_old:{LLM_OLD_SECRET},b_cur:{LLM_CUR_SECRET}"


class _FakeLeader:
    """假 DB leader 锁 + 假 sleep：共享模式测试不触真实 DB、不真实等待。"""

    def __init__(self):
        self.acquire_result = True
        self.acquire_error = None
        self.release_error = None
        self.acquire_calls: list[dict] = []
        self.release_calls: list[str] = []
        self.sleep_calls: list[float] = []
        self.sleep_cb = None

    def acquire(self, lock_key, ttl=60, **kwargs):
        self.acquire_calls.append({"key": lock_key, "ttl": ttl, "kwargs": kwargs})
        if self.acquire_error is not None:
            raise self.acquire_error
        return self.acquire_result

    def release(self, lock_key, **kwargs):
        self.release_calls.append(lock_key)
        if self.release_error is not None:
            raise self.release_error
        return None

    def sleep(self, seconds):
        self.sleep_calls.append(seconds)
        if self.sleep_cb is not None:
            self.sleep_cb(seconds)


@pytest.fixture(autouse=True)
def _isolate_reload(monkeypatch):
    """隔离 security_config.reload 的全局副作用并记录调用次数。"""
    calls: list[int] = []
    monkeypatch.setattr(sc, "reload", lambda: calls.append(1) or {})
    for name in ("JWT_SECRET", "ADMIN_JWT_SECRET", "GRAPE_LLM_TOKEN_SECRET",
                 "RUNTIME_TASK_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    yield calls
    rot.stop_rotation_scheduler()


@pytest.fixture(autouse=True)
def _fake_leader(monkeypatch):
    fake = _FakeLeader()
    monkeypatch.setattr(rot, "acquire_lock", fake.acquire)
    monkeypatch.setattr(rot, "release_lock", fake.release)
    monkeypatch.setattr(rot, "_sleep", fake.sleep)
    yield fake


def _base_cfg(*, global_enabled=True, jwt_enabled=True, admin_enabled=True,
              llm_enabled=True, interval_days=30, grace_days=30,
              grace_minutes=70, mode="single_host", propagation_seconds=0):
    return {
        "env": "development",
        "jwt": {"secret_keys": JWT_POOL, "kid_current": "j_cur"},
        "admin_jwt": {"secret_keys": ADMIN_POOL, "kid_current": "a_cur"},
        "llm_broker": {"secret_keys": LLM_POOL, "kid_current": "b_cur"},
        "key_rotation": {
            "enabled": global_enabled,
            "mode": mode,
            "propagation_seconds": propagation_seconds,
            "check_interval_minutes": 60,
            "domains": {
                "jwt": {"enabled": jwt_enabled, "interval_days": interval_days,
                        "grace_days": grace_days},
                "admin_jwt": {"enabled": admin_enabled, "interval_days": interval_days,
                              "grace_days": grace_days},
                "llm_broker": {"enabled": llm_enabled, "interval_days": interval_days,
                               "grace_minutes": grace_minutes},
            },
        },
    }


def _shared_cfg(**kwargs):
    """仅启用 jwt 的 shared 配置，隔离单域两阶段行为。"""
    kw = {"mode": "shared", "jwt_enabled": True, "admin_enabled": False,
          "llm_enabled": False, "propagation_seconds": 0}
    kw.update(kwargs)
    return _base_cfg(**kw)


def _write_config(path, cfg, *, mode=0o600):
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    os.chmod(path, mode)
    return path


def _read_config(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_policy_default_grace_is_per_domain():
    """省略宽限：jwt/admin=30 天，llm_broker=票 TTL+余量（默认 70 分钟）；显式单位仍生效。"""
    policy = rot._parse_rotation_policy({"key_rotation": {
        "enabled": True,
        "domains": {
            "jwt": {"enabled": True},
            "admin_jwt": {"enabled": True},
            "llm_broker": {"enabled": True},
        },
    }})
    assert policy["domains"]["jwt"]["grace_seconds"] == 30 * 86400
    assert policy["domains"]["admin_jwt"]["grace_seconds"] == 30 * 86400
    assert policy["domains"]["llm_broker"]["grace_seconds"] == 70 * 60
    assert policy["warnings"] == []

    explicit = rot._parse_rotation_policy({"key_rotation": {
        "domains": {
            "jwt": {"grace_minutes": 5},
            "llm_broker": {"grace_days": 2},
        },
    }})
    assert explicit["domains"]["jwt"]["grace_seconds"] == 5 * 60
    assert explicit["domains"]["llm_broker"]["grace_seconds"] == 2 * 86400
    assert explicit["warnings"] == []

    # M-01：显式 60 分钟 < 默认票 TTL（3600+300=3900s）→ 告警，但不改变显式宽限行为
    short = rot._parse_rotation_policy({"key_rotation": {
        "domains": {"llm_broker": {"grace_minutes": 60}},
    }})
    assert short["domains"]["llm_broker"]["grace_seconds"] == 3600
    assert short["warnings"] and "TTL" in short["warnings"][0]


def _pool(data_or_block, domain=None):
    block = data_or_block[domain] if domain else data_or_block
    return dict(item.split(":", 1) for item in block["secret_keys"].split(","))


def test_rotate_jwt_generates_new_kid_secret_retire_and_backup(tmp_path, _isolate_reload):
    path = _write_config(tmp_path / "security.json", _base_cfg())
    old_bytes = path.read_bytes()

    res = rot.rotate_domain("jwt", now=NOW, config_path=path)

    assert res["ok"] and res["rotated"] and res["applied"] and not res["dry_run"]
    assert res["old_kid"] == "j_cur"
    assert res["new_kid"].startswith("j") and res["new_kid"] != "j_cur"
    assert _isolate_reload == [1]
    data = _read_config(path)
    jwt = data["jwt"]
    pool = _pool(jwt)
    assert set(pool) == {"j_old", "j_cur", res["new_kid"]}
    new_secret = pool[res["new_kid"]]
    assert len(new_secret) >= 32
    assert new_secret not in {pool["j_old"], pool["j_cur"]}
    assert jwt["kid_current"] == res["new_kid"]
    assert jwt["last_rotated_at"] == NOW
    assert jwt["retire_after"] == {"j_cur": "2026-01-31T00:00:00Z"}
    assert new_secret not in json.dumps(res, ensure_ascii=False)
    backup = tmp_path / "security.json.bak-key-rotation"
    assert backup.read_bytes() == old_bytes
    assert res["backup_path"] == str(backup)
    assert not [p.name for p in tmp_path.iterdir() if ".tmp-" in p.name]


def test_rotate_admin_and_llm_prefixes_and_grace_units(tmp_path):
    path = _write_config(tmp_path / "security.json", _base_cfg())

    admin_res = rot.rotate_domain("admin_jwt", now=NOW, config_path=path)
    llm_res = rot.rotate_domain("llm_broker", now=NOW, config_path=path)

    assert admin_res["new_kid"].startswith("aj")
    assert llm_res["new_kid"].startswith("bk")
    data = _read_config(path)
    admin_pool = _pool(data, "admin_jwt")
    llm_pool = _pool(data, "llm_broker")
    assert data["admin_jwt"]["kid_current"] == admin_res["new_kid"]
    assert data["llm_broker"]["kid_current"] == llm_res["new_kid"]
    assert len(admin_pool[admin_res["new_kid"]]) >= 32
    assert len(llm_pool[llm_res["new_kid"]]) >= 32
    # grace_days=30 / grace_minutes=70 各自生效
    assert data["admin_jwt"]["retire_after"]["a_cur"] == "2026-01-31T00:00:00Z"
    assert data["llm_broker"]["retire_after"]["b_cur"] == "2026-01-01T01:10:00Z"


@pytest.mark.parametrize("existing,expected", [
    ("2026-06-01T00:00:00Z", "2026-06-01T00:00:00Z"),   # 已有更晚宽限：保留
    ("2026-01-10T00:00:00Z", "2026-01-31T00:00:00Z"),   # 已有更早：延长到 now+grace
])
def test_rotate_preserves_later_retire_after(tmp_path, existing, expected):
    cfg = _base_cfg()
    cfg["jwt"]["retire_after"] = {"j_cur": existing}
    path = _write_config(tmp_path / "security.json", cfg)

    rot.rotate_domain("jwt", now=NOW, config_path=path)

    assert _read_config(path)["jwt"]["retire_after"]["j_cur"] == expected


def test_rotate_avoids_reusing_env_jwt_and_other_pool_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "env-jwt-" + "g" * 33)
    path = _write_config(tmp_path / "security.json", _base_cfg())
    fresh = "fresh-" + "h" * 26
    candidates = iter([os.environ["JWT_SECRET"], JWT_OLD_SECRET,
                       ADMIN_OLD_SECRET, fresh])
    monkeypatch.setattr(rot.secrets, "token_urlsafe",
                        lambda _n=32: next(candidates))

    res = rot.rotate_domain("admin_jwt", now=NOW, config_path=path)

    pool = _pool(_read_config(path), "admin_jwt")
    new_secret = pool[res["new_kid"]]
    assert new_secret == fresh
    assert len(new_secret) >= 32
    assert new_secret not in {os.environ["JWT_SECRET"], JWT_OLD_SECRET,
                              ADMIN_OLD_SECRET}


def test_rotate_raises_without_side_effect_when_no_unique_secret(tmp_path, monkeypatch):
    path = _write_config(tmp_path / "security.json", _base_cfg())
    before = path.read_bytes()
    monkeypatch.setattr(rot.secrets, "token_urlsafe", lambda _n=32: JWT_OLD_SECRET)

    with pytest.raises(rot.RotationError, match="secret"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)

    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert not (tmp_path / "security.json.rotation.lock").exists()


def test_run_due_baseline_then_rotates_at_interval_and_prunes_after_grace(tmp_path):
    path = _write_config(tmp_path / "security.json", _base_cfg())

    baseline = rot.run_due_rotations(now=NOW, config_path=path)
    assert baseline["changed"] and baseline["applied"]
    assert baseline["baselined"] == ["jwt", "admin_jwt", "llm_broker"]
    assert baseline["rotated"] == []
    data = _read_config(path)
    for domain, pool_raw in (("jwt", JWT_POOL), ("admin_jwt", ADMIN_POOL),
                             ("llm_broker", LLM_POOL)):
        assert data[domain]["secret_keys"] == pool_raw
        assert data[domain]["last_rotated_at"] == NOW
    backup = tmp_path / "security.json.bak-key-rotation"
    assert backup.exists()
    backup_mtime = backup.stat().st_mtime_ns

    # 未到期：不重写配置（mtime 不变）、不产生新备份
    mtime = path.stat().st_mtime_ns
    time.sleep(0.02)
    not_due = rot.run_due_rotations(now="2026-01-02T00:00:00Z", config_path=path)
    assert not not_due["changed"] and not not_due["applied"]
    assert path.stat().st_mtime_ns == mtime
    assert backup.stat().st_mtime_ns == backup_mtime

    # 到期：轮换，旧 current 记 retire_after，旧 key 在宽限期内保留
    first = rot.run_due_rotations(now="2026-01-31T00:00:00Z", config_path=path)
    assert first["changed"] and set(first["rotated"]) == {
        "jwt", "admin_jwt", "llm_broker"}
    data = _read_config(path)
    jwt_new = data["jwt"]["kid_current"]
    assert jwt_new.startswith("j") and jwt_new != "j_cur"
    assert data["jwt"]["retire_after"]["j_cur"] == "2026-03-02T00:00:00Z"
    assert "j_cur" in _pool(data["jwt"])
    assert "j_old" in _pool(data["jwt"])

    # 再过一轮到期：j_cur 宽限已过被 prune；无 retire_after 的 j_old 保留
    later = rot.run_due_rotations(now="2026-03-03T00:00:00Z", config_path=path)
    assert later["changed"] and "jwt" in later["rotated"]
    data = _read_config(path)
    jwt_pool = _pool(data, "jwt")
    assert "j_cur" not in jwt_pool and "j_old" in jwt_pool
    assert "j_cur" not in data["jwt"]["retire_after"]
    assert data["jwt"]["kid_current"] in jwt_pool


def test_run_due_prunes_expired_keys_but_keeps_current(tmp_path):
    cfg = _base_cfg()
    cfg["jwt"]["last_rotated_at"] = NOW
    cfg["jwt"]["retire_after"] = {
        "j_old": "2025-12-31T00:00:00Z",
        "j_cur": "2025-12-31T00:00:00Z",  # current 即使到期也不得删除
    }
    path = _write_config(tmp_path / "security.json", cfg)

    res = rot.run_due_rotations(now=NOW, config_path=path)

    assert res["changed"] and res["domains"]["jwt"]["action"] == "pruned"
    assert res["pruned"]["jwt"] == ["j_old"]
    data = _read_config(path)
    assert set(_pool(data, "jwt")) == {"j_cur"}
    assert data["jwt"]["kid_current"] == "j_cur"
    assert "j_cur" in data["jwt"]["retire_after"]
    assert "j_old" not in data["jwt"]["retire_after"]
    # 没有可 prune 的 key 时不再写文件
    mtime = path.stat().st_mtime_ns
    time.sleep(0.02)
    again = rot.run_due_rotations(now=NOW, config_path=path)
    assert not again["changed"] and not again["applied"]
    assert path.stat().st_mtime_ns == mtime


def test_prune_domain_keeps_current_and_is_noop_without_due_keys(tmp_path):
    cfg = _base_cfg()
    cfg["jwt"]["retire_after"] = {
        "j_old": "2025-12-31T00:00:00Z",
        "j_cur": "2025-12-31T00:00:00Z",
    }
    path = _write_config(tmp_path / "security.json", cfg)

    res = rot.prune_domain("jwt", now=NOW, config_path=path)

    assert res["changed"] and res["applied"]
    assert res["pruned"] == ["j_old"] and res["kept"] == ["j_cur"]
    data = _read_config(path)
    assert data["jwt"]["kid_current"] == "j_cur"
    assert set(_pool(data, "jwt")) == {"j_cur"}
    mtime = path.stat().st_mtime_ns
    time.sleep(0.02)
    again = rot.prune_domain("jwt", now=NOW, config_path=path)
    assert not again["changed"] and not again["applied"]
    assert again["action"] == "noop"
    assert path.stat().st_mtime_ns == mtime


def test_auto_rotation_skips_disabled_and_env_only_without_writing(tmp_path, monkeypatch):
    # 全局关闭
    cfg = _base_cfg(global_enabled=False)
    path = _write_config(tmp_path / "global.json", cfg)
    before = path.read_bytes()
    res = rot.run_due_rotations(now=NOW, config_path=path)
    assert not res["changed"] and res["domains"]["jwt"]["skipped_reason"] == "global_disabled"
    assert path.read_bytes() == before
    assert not (tmp_path / "global.json.bak-key-rotation").exists()
    assert not (tmp_path / "global.json.rotation.lock").exists()
    # 手动 rotate 不受自动开关限制（显式运维动作）
    manual = rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert manual["applied"] and _read_config(path)["jwt"]["kid_current"] == manual["new_kid"]

    # 域关闭（其余域也关闭，确保只验证 jwt 跳过且无任何写入）
    cfg = _base_cfg(jwt_enabled=False, admin_enabled=False, llm_enabled=False)
    path = _write_config(tmp_path / "domain.json", cfg)
    before = path.read_bytes()
    res = rot.run_due_rotations(now=NOW, config_path=path)
    assert not res["changed"]
    assert res["domains"]["jwt"]["skipped_reason"] == "domain_disabled"
    assert path.read_bytes() == before

    # 仅 env 回退：不自动转池、不写基线
    monkeypatch.setenv("JWT_SECRET", "env-jwt-" + "i" * 33)
    cfg = _base_cfg(admin_enabled=False, llm_enabled=False)
    cfg["jwt"] = {"secret_keys": "", "kid_current": ""}
    path = _write_config(tmp_path / "env-only.json", cfg)
    before = path.read_bytes()
    res = rot.run_due_rotations(now=NOW, config_path=path)
    assert not res["changed"]
    assert res["domains"]["jwt"]["skipped_reason"] == "pool_not_configured"
    assert path.read_bytes() == before
    assert not (tmp_path / "env-only.json.bak-key-rotation").exists()
    with pytest.raises(rot.RotationError, match="secret_keys"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)
    status = rot.rotation_status(now=NOW, config_path=path)
    assert status["domains"]["jwt"]["configured"] is False
    assert status["domains"]["jwt"]["env_fallback"] is True
    assert "env-jwt-" not in json.dumps(status, ensure_ascii=False)


@pytest.mark.parametrize("case,needle", [
    ("malformed_json", "JSON"),
    ("missing_kid", "kid_current"),
    ("bad_retire_after", "retire_after"),
    ("bad_interval", "interval_days"),
])
def test_invalid_config_is_rejected_without_touching_file(tmp_path, case, needle):
    path = tmp_path / "security.json"
    if case == "malformed_json":
        path.write_text("{not-json", encoding="utf-8")
    else:
        cfg = _base_cfg()
        if case == "missing_kid":
            cfg["jwt"]["kid_current"] = "ghost"
        elif case == "bad_retire_after":
            cfg["jwt"]["retire_after"] = {"j_old": "not-a-time"}
        elif case == "bad_interval":
            cfg["key_rotation"]["domains"]["jwt"]["interval_days"] = 0
        _write_config(path, cfg)
    before = path.read_bytes()

    calls = [
        lambda: rot.rotate_domain("jwt", now=NOW, config_path=path),
        lambda: rot.prune_domain("jwt", now=NOW, config_path=path),
        lambda: rot.run_due_rotations(now="2026-02-01T00:00:00Z", config_path=path),
    ]
    if case == "malformed_json":
        calls.append(lambda: rot.rotation_status(now=NOW, config_path=path))
    for call in calls:
        with pytest.raises(rot.RotationError, match=needle):
            call()
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()


def test_dry_run_reports_changes_without_writing(tmp_path):
    path = _write_config(tmp_path / "security.json", _base_cfg())
    before = path.read_bytes()

    rotate_res = rot.rotate_domain("jwt", now=NOW, dry_run=True, config_path=path)
    assert rotate_res["dry_run"] and rotate_res["changed"] and not rotate_res["applied"]
    assert rotate_res["new_kid"].startswith("j")
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()

    due_res = rot.run_due_rotations(now=NOW, dry_run=True, config_path=path)
    assert due_res["dry_run"] and due_res["changed"] and not due_res["applied"]
    assert "jwt" in due_res["baselined"]
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()

    cfg = _base_cfg()
    cfg["jwt"]["retire_after"] = {"j_old": "2025-12-31T00:00:00Z"}
    _write_config(path, cfg)
    before = path.read_bytes()
    prune_res = rot.prune_domain("jwt", now=NOW, dry_run=True, config_path=path)
    assert prune_res["dry_run"] and prune_res["changed"] and not prune_res["applied"]
    assert prune_res["pruned"] == ["j_old"]
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()


def test_atomic_write_failure_preserves_original_and_cleans_temp(tmp_path, monkeypatch):
    path = _write_config(tmp_path / "security.json", _base_cfg())
    before = path.read_bytes()
    real_replace = rot.os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if os.path.abspath(dst) == os.path.abspath(path):
            raise OSError("simulated replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(rot.os, "replace", flaky_replace)
    with pytest.raises(rot.RotationError, match="写入"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)

    assert calls["n"] == 2          # 备份成功、目标替换失败
    assert path.read_bytes() == before
    assert not [p.name for p in tmp_path.iterdir() if ".tmp-" in p.name]
    backup = tmp_path / "security.json.bak-key-rotation"
    assert backup.exists() and backup.read_bytes() == before


@pytest.mark.skipif(os.name == "nt", reason="Windows chmod 不保留 POSIX mode 位")
def test_preserves_file_mode_and_backup_is_private(tmp_path):
    path = _write_config(tmp_path / "security.json", _base_cfg(), mode=0o640)

    rot.rotate_domain("jwt", now=NOW, config_path=path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    backup = tmp_path / "security.json.bak-key-rotation"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_run_due_rotates_all_due_domains_in_one_write(tmp_path, _isolate_reload):
    cfg = _base_cfg()
    for domain in ("jwt", "admin_jwt", "llm_broker"):
        cfg[domain]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)
    old_bytes = path.read_bytes()

    res = rot.run_due_rotations(now=NOW, config_path=path)

    assert res["changed"] and res["applied"]
    assert set(res["rotated"]) == {"jwt", "admin_jwt", "llm_broker"}
    assert _isolate_reload == [1]
    assert (tmp_path / "security.json.bak-key-rotation").read_bytes() == old_bytes
    data = _read_config(path)
    for domain, prefix in (("jwt", "j"), ("admin_jwt", "aj"), ("llm_broker", "bk")):
        pool = _pool(data, domain)
        kid = data[domain]["kid_current"]
        assert kid.startswith(prefix)
        assert len(pool[kid]) >= 32
        assert kid not in {"j_cur", "a_cur", "b_cur"}


def test_status_reports_states_and_never_leaks_secrets(tmp_path):
    cfg = _base_cfg()
    cfg["admin_jwt"]["last_rotated_at"] = NOW
    cfg["llm_broker"] = {"secret_keys": "", "kid_current": ""}
    path = _write_config(tmp_path / "security.json", cfg)

    status = rot.rotation_status(now="2026-02-01T00:00:00Z", config_path=path)

    assert status["enabled"] is True and status["config_exists"] is True
    assert status["domains"]["jwt"]["state"] == "baseline"
    assert status["domains"]["admin_jwt"]["state"] == "due"
    assert status["domains"]["llm_broker"]["state"] == "unconfigured"
    assert status["domains"]["llm_broker"]["configured"] is False
    assert status["domains"]["jwt"]["kid_current"] == "j_cur"
    dumped = json.dumps(status, ensure_ascii=False)
    for secret in (JWT_OLD_SECRET, JWT_CUR_SECRET, ADMIN_OLD_SECRET, ADMIN_CUR_SECRET,
                   LLM_OLD_SECRET, LLM_CUR_SECRET):
        assert secret not in dumped

    # 非法域状态以 error 呈现而非崩溃/泄露
    bad = _base_cfg()
    bad["jwt"]["kid_current"] = "ghost"
    bad_path = _write_config(tmp_path / "bad.json", bad)
    bad_status = rot.rotation_status(now=NOW, config_path=bad_path)
    assert bad_status["domains"]["jwt"]["state"] == "invalid"
    assert "kid_current" in bad_status["domains"]["jwt"]["error"]


def test_scheduler_is_idempotent_and_disabled_has_no_side_effects(tmp_path, monkeypatch):
    cfg = _base_cfg(global_enabled=False)
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()
    calls = {"n": 0}

    def fake_run_due(*args, **kwargs):
        calls["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(rot, "run_due_rotations", fake_run_due)
    assert rot.start_rotation_scheduler(config_path=str(path), interval_seconds=0.02) is True
    assert rot.start_rotation_scheduler(config_path=str(path), interval_seconds=0.02) is False
    time.sleep(0.12)
    assert calls["n"] == 0
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert not (tmp_path / "security.json.rotation.lock").exists()
    assert rot.stop_rotation_scheduler() is True
    assert rot.stop_rotation_scheduler() is False

    # 启用且池已配置：调度器确实驱动 run_due
    enabled_path = _write_config(tmp_path / "enabled.json", _base_cfg())
    assert rot.start_rotation_scheduler(config_path=str(enabled_path), interval_seconds=0.02) is True
    deadline = time.time() + 2.0
    while time.time() < deadline and calls["n"] == 0:
        time.sleep(0.02)
    assert calls["n"] >= 1
    assert rot.stop_rotation_scheduler() is True


def test_cli_status_rotate_dry_run_prune_and_exit_codes(tmp_path):
    path = _write_config(tmp_path / "security.json", _base_cfg())

    def run(*args):
        return subprocess.run(
            [sys.executable, SCRIPT, "--config", str(path), *args],
            capture_output=True, text=True, timeout=60, cwd=ROOT)

    status = run("--status", "--now", NOW, "--json")
    assert status.returncode == 0, status.stderr
    payload = json.loads(status.stdout)
    assert payload["domains"]["jwt"]["kid_current"] == "j_cur"
    assert JWT_CUR_SECRET not in status.stdout

    rotated = run("--rotate", "jwt", "--now", NOW, "--json")
    assert rotated.returncode == 0, rotated.stderr
    rotate_payload = json.loads(rotated.stdout)
    assert rotate_payload["applied"] and rotate_payload["new_kid"].startswith("j")
    assert _read_config(path)["jwt"]["kid_current"] == rotate_payload["new_kid"]

    before = path.read_bytes()
    dry = run("--rotate", "jwt", "--now", "2026-02-01T00:00:00Z", "--dry-run", "--json")
    assert dry.returncode == 0 and json.loads(dry.stdout)["dry_run"]
    assert path.read_bytes() == before

    pruned = run("--prune", "jwt", "--now", "2026-06-01T00:00:00Z", "--json")
    assert pruned.returncode == 0, pruned.stderr
    assert "j_cur" in json.loads(pruned.stdout)["pruned"]

    bad_domain = run("--rotate", "nope")
    assert bad_domain.returncode == 2
    no_action = run()
    assert no_action.returncode == 2

    bad_config = tmp_path / "bad.json"
    bad_config.write_text("{bad", encoding="utf-8")
    failed = subprocess.run(
        [sys.executable, SCRIPT, "--config", str(bad_config), "--rotate", "jwt", "--json"],
        capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert failed.returncode == 1
    assert json.loads(failed.stdout)["ok"] is False


def test_cli_run_due_dry_run_reports_baseline(tmp_path):
    path = _write_config(tmp_path / "security.json", _base_cfg())
    before = path.read_bytes()
    proc = subprocess.run(
        [sys.executable, SCRIPT, "--config", str(path), "--run-due",
         "--now", NOW, "--dry-run", "--json"],
        capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["dry_run"] and payload["changed"] and not payload["applied"]
    assert "jwt" in payload["baselined"]
    assert path.read_bytes() == before


# ─────────────────────────── mode / shared 多实例安全 ───────────────────────────

PENDING_SECRET = "p-pending-" + "p" * 30


def _staged_cfg(*, propagation_seconds=5, pending_kid="j_pending",
                pending_since=NOW, current="j_cur", old="j_cur",
                retire_after=None, last="2025-11-01T00:00:00Z"):
    cfg = _shared_cfg(propagation_seconds=propagation_seconds)
    cfg["jwt"]["secret_keys"] = (
        f"j_old:{JWT_OLD_SECRET},j_cur:{JWT_CUR_SECRET},j_pending:{PENDING_SECRET}")
    cfg["jwt"]["kid_current"] = current
    cfg["jwt"]["pending_kid"] = pending_kid
    cfg["jwt"]["pending_since"] = pending_since
    cfg["jwt"]["pending_old_kid"] = old
    cfg["jwt"]["last_rotated_at"] = last
    if retire_after is not None:
        cfg["jwt"]["retire_after"] = retire_after
    return cfg


@pytest.mark.parametrize("mode", ["", "bogus"])
def test_auto_rotation_requires_declared_mode(tmp_path, mode):
    cfg = _shared_cfg(mode=mode)
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    with pytest.raises(rot.RotationError, match="mode"):
        rot.run_due_rotations(now=NOW, config_path=path)
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert not (tmp_path / "security.json.rotation.lock").exists()

    status = rot.rotation_status(now=NOW, config_path=path)
    assert status["mode"] == mode
    assert status["armed"] is False
    assert status["mode_error"]

    if mode:
        # 非法枚举：手动 rotate/prune 也报错且不写
        with pytest.raises(rot.RotationError, match="mode"):
            rot.rotate_domain("jwt", now=NOW, config_path=path)
        with pytest.raises(rot.RotationError, match="mode"):
            rot.prune_domain("jwt", now=NOW, config_path=path)
        assert path.read_bytes() == before
    else:
        # 未声明 mode：手动 rotate 仍按单机原子执行
        res = rot.rotate_domain("jwt", now=NOW, config_path=path)
        assert res["applied"] and res["mode"] == ""
        assert res["staged"] is False and res["finalized"] is False
        assert _read_config(path)["jwt"]["kid_current"] == res["new_kid"]


def test_cli_run_due_and_status_mode_armed(tmp_path):
    cfg = _shared_cfg(mode="")
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    status = subprocess.run(
        [sys.executable, SCRIPT, "--config", str(path), "--status", "--now", NOW, "--json"],
        capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert status.returncode == 0, status.stderr
    payload = json.loads(status.stdout)
    assert payload["armed"] is False and payload["mode"] == ""
    assert payload["mode_error"]
    assert payload["domains"]["jwt"]["pending_kid"] is None

    run_due = subprocess.run(
        [sys.executable, SCRIPT, "--config", str(path), "--run-due",
         "--now", NOW, "--json"],
        capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert run_due.returncode == 1
    err = json.loads(run_due.stdout)
    assert err["ok"] is False and "mode" in err["error"]
    assert path.read_bytes() == before

    # shared：status 展示 armed / leader_lock / pending，且不触 DB、不写文件
    staged = _staged_cfg(propagation_seconds=5)
    staged_path = _write_config(tmp_path / "staged.json", staged)
    staged_before = staged_path.read_bytes()
    st2 = subprocess.run(
        [sys.executable, SCRIPT, "--config", str(staged_path), "--status",
         "--now", NOW, "--json"],
        capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert st2.returncode == 0, st2.stderr
    p2 = json.loads(st2.stdout)
    assert p2["mode"] == "shared" and p2["armed"] is True
    assert p2["propagation_seconds"] == 5
    assert p2["pending_kid"] == "j_pending"
    assert p2["domains"]["jwt"]["pending"] is True
    assert p2["leader_lock"]["required"] is True
    assert PENDING_SECRET not in st2.stdout
    assert staged_path.read_bytes() == staged_before


def test_enabled_false_skips_even_invalid_mode_and_manual_undeclared_atomic(tmp_path):
    cfg = _shared_cfg(mode="bogus", global_enabled=False)
    path = _write_config(tmp_path / "disabled.json", cfg)
    before = path.read_bytes()
    res = rot.run_due_rotations(now=NOW, config_path=path)
    assert not res["changed"] and res["domains"]["jwt"]["skipped_reason"] == "global_disabled"
    assert path.read_bytes() == before
    status = rot.rotation_status(now=NOW, config_path=path)
    assert status["enabled"] is False and status["armed"] is False

    cfg2 = _base_cfg(mode="", global_enabled=False, admin_enabled=False,
                     llm_enabled=False)
    path2 = _write_config(tmp_path / "undeclared.json", cfg2)
    res2 = rot.run_due_rotations(now=NOW, config_path=path2)
    assert not res2["changed"] and not res2["applied"]
    manual = rot.rotate_domain("jwt", now=NOW, config_path=path2)
    assert manual["applied"] and manual["mode"] == ""


def test_shared_leader_key_is_hash_and_ttl_covers_propagation(tmp_path):
    policy = rot._parse_rotation_policy(_shared_cfg(propagation_seconds=300))
    key = rot._leader_lock_key(str(tmp_path / "security.json"))
    assert key.startswith("security-rotation:")
    digest = key.split(":", 1)[1]
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    assert "security.json" not in key and str(tmp_path) not in key
    assert rot._leader_lock_ttl(policy) == 360
    assert rot._leader_lock_ttl(
        rot._parse_rotation_policy(_shared_cfg(propagation_seconds=0))) == 120
    # TTL 随启用域数放大：3 域 × 300s + 60s 余量 = 960s，不能只按单域 360s。
    all_domains = rot._parse_rotation_policy(
        _base_cfg(mode="shared", propagation_seconds=300))
    assert rot._leader_lock_ttl(all_domains) == 960


def test_shared_leader_busy_or_db_error_skips_without_writing(tmp_path, _fake_leader):
    cfg = _shared_cfg(propagation_seconds=0)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    _fake_leader.acquire_result = False
    res = rot.run_due_rotations(now=NOW, config_path=path)
    assert not res["changed"] and not res["applied"]
    assert res["leader"]["required"] is True and res["leader"]["acquired"] is False
    assert res["domains"]["jwt"]["skipped_reason"] == "leader_unavailable"
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert not (tmp_path / "security.json.rotation.lock").exists()
    assert len(_fake_leader.acquire_calls) == 1
    assert _fake_leader.release_calls == []

    # DB/端口不可用：不抛错、fail-safe 跳过、不写
    _fake_leader.acquire_calls.clear()
    _fake_leader.acquire_error = RuntimeError("db port unavailable")
    res2 = rot.run_due_rotations(now=NOW, config_path=path)
    assert not res2["changed"] and not res2["applied"]
    assert "db port unavailable" in (res2["leader"]["error"] or "")
    assert res2["domains"]["jwt"]["skipped_reason"] == "leader_unavailable"
    assert path.read_bytes() == before
    assert _fake_leader.release_calls == []

    # 手动 rotate / prune：leader 抢不到同样 fail-safe 跳过
    _fake_leader.acquire_error = None
    _fake_leader.acquire_result = False
    r_rot = rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert r_rot["applied"] is False and r_rot["action"] == "skipped"
    assert r_rot["skipped_reason"] == "leader_unavailable"
    assert r_rot["leader"]["acquired"] is False
    assert path.read_bytes() == before

    cfg2 = _shared_cfg(propagation_seconds=0)
    cfg2["jwt"]["retire_after"] = {"j_old": "2025-12-01T00:00:00Z"}
    path2 = _write_config(tmp_path / "prune.json", cfg2)
    before2 = path2.read_bytes()
    r_prune = rot.prune_domain("jwt", now=NOW, config_path=path2)
    assert r_prune["applied"] is False and r_prune["action"] == "skipped"
    assert r_prune["skipped_reason"] == "leader_unavailable"
    assert path2.read_bytes() == before2


def test_shared_two_phase_stages_then_finalizes_with_grace_and_prune(tmp_path, _fake_leader):
    cfg = _shared_cfg(propagation_seconds=5)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    cfg["jwt"]["retire_after"] = {"j_old": "2025-12-01T00:00:00Z"}
    path = _write_config(tmp_path / "security.json", cfg)
    snapshots = []

    def on_sleep(seconds):
        data = _read_config(path)
        snapshots.append(data)
        jwt = data["jwt"]
        pool = _pool(jwt)
        pending = jwt["pending_kid"]
        # stage 后：新 key 在池与 pending 中，current/last/旧 current retire 均未切换
        assert seconds == 5.0
        assert pending.startswith("j") and pending != "j_cur"
        assert pending in pool and "j_old" in pool and "j_cur" in pool
        assert jwt["pending_since"] == NOW
        assert jwt["pending_old_kid"] == "j_cur"
        assert jwt["kid_current"] == "j_cur"
        assert jwt["last_rotated_at"] == "2025-11-01T00:00:00Z"
        assert jwt["retire_after"] == {"j_old": "2025-12-01T00:00:00Z"}

    _fake_leader.sleep_cb = on_sleep
    res = rot.run_due_rotations(now=NOW, config_path=path)

    assert len(snapshots) == 1
    assert _fake_leader.sleep_calls == [5.0]
    assert len(_fake_leader.acquire_calls) == 1
    assert _fake_leader.acquire_calls[0]["ttl"] == 120
    assert _fake_leader.acquire_calls[0]["key"] == rot._leader_lock_key(str(path))
    assert len(_fake_leader.release_calls) == 1

    assert res["mode"] == "shared"
    assert res["staged"] == ["jwt"] and res["finalized"] == ["jwt"]
    assert res["rotated"] == ["jwt"]
    assert res["leader"]["acquired"] is True and res["leader"]["released"] is True
    assert res["changed"] and res["applied"]

    pending_kid = snapshots[0]["jwt"]["pending_kid"]
    data = _read_config(path)
    jwt = data["jwt"]
    pool = _pool(jwt)
    assert jwt["kid_current"] == pending_kid
    assert jwt["last_rotated_at"] == "2026-01-01T00:00:05Z"
    assert jwt["retire_after"]["j_cur"] == "2026-01-31T00:00:05Z"
    # 到期旧 key 在 finalize 的 prune 中移除；宽限期内的旧 current 保留
    assert "j_old" not in pool and "j_old" not in jwt["retire_after"]
    assert "j_cur" in pool and "j_cur" in jwt["retire_after"]
    for key in ("pending_kid", "pending_since", "pending_old_kid"):
        assert key not in jwt

    detail = res["domains"]["jwt"]
    assert detail["staged"] is True and detail["finalized"] is True
    assert detail["rotated"] is True
    assert detail["old_kid"] == "j_cur" and detail["new_kid"] == pending_kid
    assert detail["pruned"] == ["j_old"]
    assert detail["kid_current"] == pending_kid


def test_shared_pending_recovery_not_due_then_due(tmp_path, _fake_leader):
    cfg = _staged_cfg(propagation_seconds=5, pending_since=NOW,
                      last="2025-11-01T00:00:00Z",
                      retire_after={"j_old": "2025-12-01T00:00:00Z"})
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    # pending_since+5 > now：未到期，跳过不写、不等待
    res = rot.run_due_rotations(now="2026-01-01T00:00:03Z", config_path=path)
    assert not res["changed"] and not res["applied"]
    assert res["pending"]["jwt"] == {"kid": "j_pending", "since": NOW}
    assert res["staged"] == [] and res["finalized"] == []
    assert res["leader"]["acquired"] is True and res["leader"]["released"] is True
    assert _fake_leader.sleep_calls == []
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()

    # 到期：直接 finalize（不再 stage/等待），用 now 作 finalize_at，旧 current 按 now+grace
    res2 = rot.run_due_rotations(now="2026-01-01T00:00:05Z", config_path=path)
    assert res2["changed"] and res2["applied"]
    assert res2["staged"] == [] and res2["finalized"] == ["jwt"]
    assert res2["rotated"] == ["jwt"]
    assert res2["domains"]["jwt"]["staged"] is False
    assert res2["domains"]["jwt"]["finalized"] is True
    assert _fake_leader.sleep_calls == []
    data = _read_config(path)
    jwt = data["jwt"]
    assert jwt["kid_current"] == "j_pending"
    assert jwt["last_rotated_at"] == "2026-01-01T00:00:05Z"
    assert jwt["retire_after"]["j_cur"] == "2026-01-31T00:00:05Z"
    assert "j_old" not in _pool(jwt)
    for key in ("pending_kid", "pending_since", "pending_old_kid"):
        assert key not in jwt


def test_shared_pending_lost_or_current_changed_clears_pending_and_errors(tmp_path, _fake_leader):
    # pending_kid 不在池（池中无该 key）：清 pending + 报错，不切换
    cfg = _staged_cfg(propagation_seconds=0, pending_kid="ghost")
    cfg["jwt"]["secret_keys"] = f"j_old:{JWT_OLD_SECRET},j_cur:{JWT_CUR_SECRET}"
    path = _write_config(tmp_path / "lost.json", cfg)
    with pytest.raises(rot.RotationError, match="pending_kid"):
        rot.run_due_rotations(now=NOW, config_path=path)
    data = _read_config(path)
    jwt = data["jwt"]
    assert jwt["kid_current"] == "j_cur"
    assert set(_pool(jwt)) == {"j_old", "j_cur"}
    for key in ("pending_kid", "pending_since", "pending_old_kid"):
        assert key not in jwt
    assert len(_fake_leader.acquire_calls) == 1
    assert len(_fake_leader.release_calls) == 1

    # kid_current 被改：清 pending、移除孤儿 j_pending + retire_after，报错不切换
    cfg2 = _staged_cfg(propagation_seconds=0)
    cfg2["jwt"]["kid_current"] = "j_old"
    cfg2["jwt"]["retire_after"] = {"j_pending": "2026-12-31T00:00:00Z"}
    path2 = _write_config(tmp_path / "changed.json", cfg2)
    with pytest.raises(rot.RotationError, match="kid_current"):
        rot.run_due_rotations(now=NOW, config_path=path2)
    data2 = _read_config(path2)
    assert data2["jwt"]["kid_current"] == "j_old"
    assert "j_pending" not in _pool(data2, "jwt")
    assert "j_pending" not in data2["jwt"].get("retire_after", {})
    for key in ("pending_kid", "pending_since", "pending_old_kid"):
        assert key not in data2["jwt"]

    # pending 不完整（缺 pending_since）：清 pending + 移除孤儿 key，报错不切换
    cfg_incomplete = _staged_cfg(propagation_seconds=0)
    cfg_incomplete["jwt"].pop("pending_since", None)
    cfg_incomplete["jwt"]["retire_after"] = {"j_pending": "2026-12-31T00:00:00Z"}
    path_incomplete = _write_config(tmp_path / "incomplete.json", cfg_incomplete)
    with pytest.raises(rot.RotationError, match="pending"):
        rot.run_due_rotations(now=NOW, config_path=path_incomplete)
    data_inc = _read_config(path_incomplete)
    assert data_inc["jwt"]["kid_current"] == "j_cur"
    assert "j_pending" not in _pool(data_inc, "jwt")
    assert "j_pending" not in data_inc["jwt"].get("retire_after", {})
    for key in ("pending_kid", "pending_since", "pending_old_kid"):
        assert key not in data_inc["jwt"]

    # pending 已是 current：不删 current、不切换，清 pending + 报错
    cfg_current = _staged_cfg(propagation_seconds=0, pending_kid="j_cur",
                              current="j_cur", old="j_cur")
    path_current = _write_config(tmp_path / "current.json", cfg_current)
    with pytest.raises(rot.RotationError, match="pending"):
        rot.run_due_rotations(now=NOW, config_path=path_current)
    data_cur = _read_config(path_current)
    assert data_cur["jwt"]["kid_current"] == "j_cur"
    assert "j_cur" in _pool(data_cur, "jwt")
    for key in ("pending_kid", "pending_since", "pending_old_kid"):
        assert key not in data_cur["jwt"]

    # 阶段2 前 pending 完全消失：不切换、报错，并清理本次 stage 的孤儿 key
    cfg3 = _shared_cfg(propagation_seconds=2)
    cfg3["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path3 = _write_config(tmp_path / "vanished.json", cfg3)

    def on_sleep(_seconds):
        data3 = _read_config(path3)
        for key in ("pending_kid", "pending_since", "pending_old_kid"):
            data3["jwt"].pop(key, None)
        _write_config(path3, data3)

    _fake_leader.sleep_cb = on_sleep
    with pytest.raises(rot.RotationError, match="pending"):
        rot.run_due_rotations(now=NOW, config_path=path3)
    data3 = _read_config(path3)
    assert data3["jwt"]["kid_current"] == "j_cur"
    assert set(_pool(data3, "jwt")) == {"j_old", "j_cur"}
    assert data3["jwt"].get("retire_after", {}) == {}
    assert _fake_leader.release_calls  # leader 已释放


def test_shared_manual_rotate_and_prune_use_leader(tmp_path, _fake_leader):
    # 手动 shared rotate：leader + stage/wait/finalize
    cfg = _shared_cfg(propagation_seconds=2)
    path = _write_config(tmp_path / "rotate.json", cfg)
    res = rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert res["applied"] and res["staged"] and res["finalized"] and res["rotated"]
    assert res["mode"] == "shared"
    assert len(_fake_leader.acquire_calls) == 1
    assert _fake_leader.acquire_calls[0]["ttl"] == 120
    assert _fake_leader.sleep_calls == [2.0]
    assert len(_fake_leader.release_calls) == 1
    data = _read_config(path)
    assert data["jwt"]["kid_current"] == res["new_kid"]
    assert data["jwt"]["last_rotated_at"] == "2026-01-01T00:00:02Z"

    # pending 未到期：手动 rotate 也不重复 stage、不写
    cfg2 = _staged_cfg(propagation_seconds=5, pending_since=NOW)
    path2 = _write_config(tmp_path / "pending.json", cfg2)
    before2 = path2.read_bytes()
    res2 = rot.rotate_domain("jwt", now=NOW, config_path=path2)
    assert res2["action"] == "pending" and not res2["applied"]
    assert res2["staged"] is False and res2["finalized"] is False
    assert res2["pending_kid"] == "j_pending"
    assert path2.read_bytes() == before2
    assert _fake_leader.sleep_calls == [2.0]  # 未新增等待

    # pending 到期：手动 rotate 直接 finalize，不再 stage/sleep
    res3 = rot.rotate_domain("jwt", now="2026-01-01T00:00:05Z", config_path=path2)
    assert res3["finalized"] is True and res3["staged"] is False
    assert _fake_leader.sleep_calls == [2.0]
    data2 = _read_config(path2)
    assert data2["jwt"]["kid_current"] == "j_pending"
    assert data2["jwt"]["last_rotated_at"] == "2026-01-01T00:00:05Z"

    # shared prune：leader 锁 + 正常 prune
    cfg3 = _shared_cfg(propagation_seconds=0)
    cfg3["jwt"]["retire_after"] = {"j_old": "2025-12-01T00:00:00Z"}
    path3 = _write_config(tmp_path / "prune.json", cfg3)
    res4 = rot.prune_domain("jwt", now=NOW, config_path=path3)
    assert res4["applied"] and res4["pruned"] == ["j_old"]
    assert res4["leader"]["acquired"] is True and res4["leader"]["released"] is True
    assert "j_old" not in _pool(_read_config(path3), "jwt")


def test_shared_dry_run_no_lock_no_wait_no_write(tmp_path, _fake_leader):
    cfg = _shared_cfg(propagation_seconds=5)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    res = rot.run_due_rotations(now=NOW, dry_run=True, config_path=path)
    assert res["dry_run"] and res["changed"] and not res["applied"]
    assert res["mode"] == "shared"
    assert res["staged"] == ["jwt"] and res["finalized"] == ["jwt"]
    assert res["rotated"] == ["jwt"]
    assert res["leader"]["required"] is True and res["leader"]["acquired"] is False
    assert res["domains"]["jwt"]["new_kid"].startswith("j")
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert not (tmp_path / "security.json.rotation.lock").exists()
    assert _fake_leader.acquire_calls == []
    assert _fake_leader.release_calls == []
    assert _fake_leader.sleep_calls == []

    res2 = rot.rotate_domain("jwt", now=NOW, dry_run=True, config_path=path)
    assert res2["dry_run"] and res2["staged"] and res2["finalized"]
    assert path.read_bytes() == before
    assert _fake_leader.acquire_calls == [] and _fake_leader.sleep_calls == []

    cfg2 = _shared_cfg(propagation_seconds=0)
    cfg2["jwt"]["retire_after"] = {"j_old": "2025-12-01T00:00:00Z"}
    path2 = _write_config(tmp_path / "prune.json", cfg2)
    before2 = path2.read_bytes()
    res3 = rot.prune_domain("jwt", now=NOW, dry_run=True, config_path=path2)
    assert res3["dry_run"] and res3["pruned"] == ["j_old"]
    assert path2.read_bytes() == before2
    assert _fake_leader.acquire_calls == [] and _fake_leader.sleep_calls == []

    cfg3 = _shared_cfg(propagation_seconds=5)
    path3 = _write_config(tmp_path / "baseline.json", cfg3)
    before3 = path3.read_bytes()
    res4 = rot.run_due_rotations(now=NOW, dry_run=True, config_path=path3)
    assert res4["baselined"] == ["jwt"] and res4["changed"] and not res4["applied"]
    assert path3.read_bytes() == before3
    assert _fake_leader.acquire_calls == [] and _fake_leader.sleep_calls == []


def test_shared_multi_domain_baseline_then_due_rotation(tmp_path, _fake_leader):
    cfg = _base_cfg(mode="shared", propagation_seconds=0)
    path = _write_config(tmp_path / "security.json", cfg)

    base = rot.run_due_rotations(now=NOW, config_path=path)
    assert base["changed"] and base["applied"]
    assert set(base["baselined"]) == {"jwt", "admin_jwt", "llm_broker"}
    assert base["rotated"] == []
    assert len(_fake_leader.acquire_calls) == 1
    assert len(_fake_leader.release_calls) == 1
    assert _fake_leader.sleep_calls == []

    due = rot.run_due_rotations(now="2026-02-01T00:00:00Z", config_path=path)
    assert due["changed"] and due["applied"]
    assert set(due["rotated"]) == {"jwt", "admin_jwt", "llm_broker"}
    assert set(due["staged"]) == {"jwt", "admin_jwt", "llm_broker"}
    assert set(due["finalized"]) == {"jwt", "admin_jwt", "llm_broker"}
    assert _fake_leader.sleep_calls == [0.0, 0.0, 0.0]
    assert len(_fake_leader.acquire_calls) == 2
    assert len(_fake_leader.release_calls) == 2
    data = _read_config(path)
    for domain, prefix in (("jwt", "j"), ("admin_jwt", "aj"), ("llm_broker", "bk")):
        assert data[domain]["kid_current"].startswith(prefix)
        assert all(k not in data[domain] for k in ("pending_kid", "pending_since"))


def test_scheduler_undeclared_mode_and_leader_busy_do_not_write(tmp_path, monkeypatch, _fake_leader):
    # enabled=true 但 mode 未声明：scheduler 只告警，不调用 run_due、不写
    cfg = _shared_cfg(mode="")
    path = _write_config(tmp_path / "unarmed.json", cfg)
    before = path.read_bytes()
    calls = {"n": 0}
    real_run_due = rot.run_due_rotations

    def counting_run_due(*args, **kwargs):
        calls["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(rot, "run_due_rotations", counting_run_due)
    assert rot.start_rotation_scheduler(config_path=str(path), interval_seconds=0.02) is True
    time.sleep(0.12)
    assert calls["n"] == 0
    assert path.read_bytes() == before
    assert not (tmp_path / "unarmed.json.bak-key-rotation").exists()
    assert rot.stop_rotation_scheduler() is True

    # shared + leader 抢不到：scheduler 调 run_due 但 fail-safe 不写
    monkeypatch.setattr(rot, "run_due_rotations", real_run_due)
    cfg2 = _shared_cfg(propagation_seconds=0)
    cfg2["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path2 = _write_config(tmp_path / "busy.json", cfg2)
    before2 = path2.read_bytes()
    _fake_leader.acquire_result = False
    assert rot.start_rotation_scheduler(config_path=str(path2), interval_seconds=0.02) is True
    deadline = time.time() + 2.0
    while time.time() < deadline and not _fake_leader.acquire_calls:
        time.sleep(0.02)
    time.sleep(0.06)
    assert _fake_leader.acquire_calls
    assert path2.read_bytes() == before2
    assert not (tmp_path / "busy.json.bak-key-rotation").exists()
    assert rot.stop_rotation_scheduler() is True


def test_shared_pending_recovery_accepts_state_without_old_kid(tmp_path, _fake_leader):
    """兼容只写 pending_kid/pending_since 的崩溃恢复状态（无 pending_old_kid）。"""
    cfg = _staged_cfg(propagation_seconds=0, pending_since=NOW)
    cfg["jwt"].pop("pending_old_kid")
    path = _write_config(tmp_path / "security.json", cfg)

    res = rot.run_due_rotations(now=NOW, config_path=path)

    assert res["finalized"] == ["jwt"] and res["staged"] == []
    data = _read_config(path)
    jwt = data["jwt"]
    assert jwt["kid_current"] == "j_pending"
    assert jwt["last_rotated_at"] == NOW
    assert jwt["retire_after"]["j_cur"] == "2026-01-31T00:00:00Z"
    assert all(k not in jwt for k in ("pending_kid", "pending_since", "pending_old_kid"))


def test_shared_stage_survives_interrupted_wait_and_recovers(tmp_path, _fake_leader):
    """阶段1 落盘后等待被中断（模拟进程崩溃）：pending 保留、leader 释放，下次恢复 finalize。"""
    cfg = _shared_cfg(propagation_seconds=5)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)

    def interrupted(_seconds):
        raise RuntimeError("simulated crash during propagation")

    _fake_leader.sleep_cb = interrupted
    with pytest.raises(RuntimeError, match="simulated crash"):
        rot.run_due_rotations(now=NOW, config_path=path)

    data = _read_config(path)
    jwt = data["jwt"]
    pending_kid = jwt["pending_kid"]
    assert pending_kid in _pool(jwt)
    assert jwt["kid_current"] == "j_cur"
    assert jwt["last_rotated_at"] == "2025-11-01T00:00:00Z"
    assert jwt["pending_since"] == NOW
    assert len(_fake_leader.release_calls) == 1

    # 下次运行恢复：pending_since+propagation<=now 直接 finalize，不再等待
    _fake_leader.sleep_cb = None
    res = rot.run_due_rotations(now="2026-01-01T00:00:05Z", config_path=path)
    assert res["finalized"] == ["jwt"] and res["staged"] == []
    assert _fake_leader.sleep_calls == [5.0]
    data2 = _read_config(path)
    assert data2["jwt"]["kid_current"] == pending_kid
    assert data2["jwt"]["last_rotated_at"] == "2026-01-01T00:00:05Z"
    assert all(k not in data2["jwt"] for k in ("pending_kid", "pending_since", "pending_old_kid"))


def test_shared_pending_dry_run_plans_finalize_without_write(tmp_path, _fake_leader):
    cfg = _staged_cfg(propagation_seconds=5, pending_since=NOW)
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    res = rot.run_due_rotations(now="2026-01-01T00:00:05Z", dry_run=True, config_path=path)

    assert res["dry_run"] and res["changed"] and not res["applied"]
    assert res["staged"] == [] and res["finalized"] == ["jwt"]
    assert res["rotated"] == ["jwt"]
    assert res["domains"]["jwt"]["pending_kid"] is None
    assert path.read_bytes() == before
    assert _fake_leader.acquire_calls == [] and _fake_leader.sleep_calls == []


# ─────────────────────────── Round9 修复 ───────────────────────────

def _run_cli(argv):
    import scripts.rotate_security_keys as cli
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = cli.main(argv)
    return rc, out.getvalue()


def _bind_recorder(monkeypatch):
    from src.api import contracts_wiring
    events: list[str] = []
    monkeypatch.setattr(contracts_wiring, "ensure_bound", lambda: events.append("bind"))
    return events


def test_cli_shared_run_due_binds_ports_then_leader_and_rotates(tmp_path, monkeypatch, _fake_leader):
    cfg = _shared_cfg(propagation_seconds=0)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)
    events = _bind_recorder(monkeypatch)
    original_acquire = _fake_leader.acquire

    def tracking_acquire(*args, **kwargs):
        events.append("acquire")
        return original_acquire(*args, **kwargs)

    monkeypatch.setattr(rot, "acquire_lock", tracking_acquire)

    rc, out = _run_cli(["--config", str(path), "--run-due", "--now", NOW, "--json"])

    assert rc == 0, out
    assert events and events[0] == "bind"
    assert "acquire" in events and events.index("bind") < events.index("acquire")
    assert _fake_leader.acquire_calls and _fake_leader.release_calls
    data = _read_config(path)
    assert data["jwt"]["kid_current"] != "j_cur"
    assert all(k not in data["jwt"] for k in ("pending_kid", "pending_since", "pending_old_kid"))


def test_cli_shared_rotate_and_prune_bind_ports(tmp_path, monkeypatch, _fake_leader):
    events = _bind_recorder(monkeypatch)
    original_acquire = _fake_leader.acquire

    def tracking_acquire(*args, **kwargs):
        events.append("acquire")
        return original_acquire(*args, **kwargs)

    monkeypatch.setattr(rot, "acquire_lock", tracking_acquire)

    # --rotate shared
    cfg = _shared_cfg(propagation_seconds=0)
    path = _write_config(tmp_path / "rotate.json", cfg)
    rc, out = _run_cli(["--config", str(path), "--rotate", "jwt", "--now", NOW, "--json"])
    assert rc == 0, out
    assert events[0] == "bind" and "acquire" in events
    assert _read_config(path)["jwt"]["kid_current"] != "j_cur"
    acquire_count_after_rotate = len(_fake_leader.acquire_calls)

    # --prune shared（有到期 key）
    cfg2 = _shared_cfg(propagation_seconds=0)
    cfg2["jwt"]["retire_after"] = {"j_old": "2025-12-01T00:00:00Z"}
    path2 = _write_config(tmp_path / "prune.json", cfg2)
    events.clear()
    rc2, out2 = _run_cli(["--config", str(path2), "--prune", "jwt", "--now", NOW, "--json"])
    assert rc2 == 0, out2
    assert events[0] == "bind" and "acquire" in events
    assert len(_fake_leader.acquire_calls) == acquire_count_after_rotate + 1
    assert "j_old" not in _pool(_read_config(path2), "jwt")


def test_cli_shared_bind_failure_and_port_not_bound_are_nonzero(tmp_path, monkeypatch, _fake_leader):
    from src.api import contracts_wiring
    from src.kernel.ports._base import PortNotBound

    cfg = _shared_cfg(propagation_seconds=0)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    # ensure_bound 失败 → 明确错误、非 0、不触 leader、不写
    def fail_bind():
        raise PortNotBound("pipeline")

    monkeypatch.setattr(contracts_wiring, "ensure_bound", fail_bind)
    rc, out = _run_cli(["--config", str(path), "--run-due", "--now", NOW, "--json"])
    assert rc == 1
    assert "kernel port" in out or "ensure_bound" in out
    assert path.read_bytes() == before
    assert _fake_leader.acquire_calls == []
    assert not (tmp_path / "security.json.bak-key-rotation").exists()

    # ensure_bound 返回但端口仍未绑定（acquire 抛 PortNotBound）→ 不得静默 exit 0
    monkeypatch.setattr(contracts_wiring, "ensure_bound", lambda: None)

    def raise_port_not_bound(*args, **kwargs):
        raise PortNotBound("pipeline")

    monkeypatch.setattr(rot, "acquire_lock", raise_port_not_bound)
    rc2, out2 = _run_cli(["--config", str(path), "--run-due", "--now", NOW, "--json"])
    assert rc2 == 1
    assert "kernel port" in out2 or "PortNotBound" in out2
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert _fake_leader.release_calls == []


def test_cli_status_dry_run_and_noop_prune_bind_ports_but_not_leader(
        tmp_path, monkeypatch, _fake_leader):
    cfg = _shared_cfg(propagation_seconds=0)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"  # due for status/dry-run
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()
    events = _bind_recorder(monkeypatch)

    rc, out = _run_cli(["--config", str(path), "--status", "--now", NOW, "--json"])
    assert rc == 0, out
    rc2, out2 = _run_cli(["--config", str(path), "--run-due", "--dry-run",
                          "--now", NOW, "--json"])
    assert rc2 == 0, out2
    # 无 retire_after 的 shared prune：no-op，不抢 leader、不建锁文件
    rc3, out3 = _run_cli(["--config", str(path), "--prune", "jwt",
                          "--now", NOW, "--json"])
    assert rc3 == 0, out3

    # CS5-16：密钥环读经 MgmtService 契约，所有 CLI 动作都先绑定 kernel ports
    assert events == ["bind", "bind", "bind"]
    assert _fake_leader.acquire_calls == [] and _fake_leader.release_calls == []
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.rotation.lock").exists()
    assert not (tmp_path / "security.json.bak-key-rotation").exists()


def test_cli_import_db_binds_ports_before_keyring_store_io(tmp_path, monkeypatch):
    from src.api import contracts_wiring
    from src.kernel import security_keyring_store as store
    path = _write_config(tmp_path / "security.json", _shared_cfg(propagation_seconds=0))
    events: list[str] = []
    monkeypatch.setattr(contracts_wiring, "ensure_bound", lambda: events.append("bind"))
    monkeypatch.setattr(store, "bootstrap_from_file",
                        lambda *a, **k: events.append("bootstrap") or {
                            "applied": False, "already_present": False,
                            "source_path": str(path), "meta_key": store.META_KEY,
                            "env": "development", "keys": [], "credential_key_kids": [],
                            "jwt": {}, "admin_jwt": {}, "llm_broker": {}})
    rc, out = _run_cli(["--config", str(path), "--import-db", "--dry-run", "--json"])
    assert rc == 0, out
    assert events[:2] == ["bind", "bootstrap"]


def test_port_not_bound_raises_instead_of_leader_busy_skip(tmp_path, _fake_leader):
    from src.kernel.ports._base import PortNotBound

    cfg = _shared_cfg(propagation_seconds=0)
    cfg["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    _fake_leader.acquire_error = PortNotBound("pipeline")
    with pytest.raises(rot.RotationError, match="kernel port"):
        rot.run_due_rotations(now=NOW, config_path=path)
    assert path.read_bytes() == before
    assert _fake_leader.release_calls == []
    assert not (tmp_path / "security.json.bak-key-rotation").exists()

    with pytest.raises(rot.RotationError, match="kernel port"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert path.read_bytes() == before

    # 被包装成 RuntimeError 的 PortNotBound 文案也不能当 leader busy
    _fake_leader.acquire_error = RuntimeError(
        "kernel port 'pipeline' is not bound. The assembly layer must bind it")
    with pytest.raises(rot.RotationError, match="kernel port"):
        rot.run_due_rotations(now=NOW, config_path=path)
    assert path.read_bytes() == before

    # 端口候选依赖缺失（Aggregate AttributeError）同属装配错误，不得静默 skip
    _fake_leader.acquire_error = AttributeError(
        "'ensure_user_mapping_schema' not found in any port candidate: src.domains.mgmt.auth")
    with pytest.raises(rot.RotationError, match="port"):
        rot.run_due_rotations(now=NOW, config_path=path)
    assert path.read_bytes() == before


class _FakeFcntl:
    LOCK_EX = 1
    LOCK_UN = 2

    @staticmethod
    def flock(fd, op):
        if op == _FakeFcntl.LOCK_EX:
            raise OSError("simulated flock failure")
        return None


def test_file_lock_fail_closed_when_posix_lock_fails(tmp_path, monkeypatch):
    path = _write_config(tmp_path / "security.json", _base_cfg())
    before = path.read_bytes()
    monkeypatch.setattr(rot, "fcntl", _FakeFcntl)
    lock_path = str(path) + ".rotation.lock"

    with pytest.raises(rot.RotationError, match="文件锁|flock"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()
    assert "j_cur" == _read_config(path)["jwt"]["kid_current"]

    # os.open 锁文件失败同样 fail-closed
    real_open = rot.os.open

    def fail_lock_open(p, flags, mode=0o777):
        if os.path.abspath(str(p)) == os.path.abspath(lock_path):
            raise OSError("simulated lock open failure")
        return real_open(p, flags, mode)

    monkeypatch.setattr(rot.os, "open", fail_lock_open)
    with pytest.raises(rot.RotationError, match="文件锁|锁文件"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.bak-key-rotation").exists()


def test_file_lock_windows_fallback_process_lock_without_fcntl(tmp_path, monkeypatch):
    monkeypatch.setattr(rot, "fcntl", None)
    path = _write_config(tmp_path / "security.json", _base_cfg())
    res = rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert res["applied"]
    assert _read_config(path)["jwt"]["kid_current"] == res["new_kid"]
    # 无 fcntl 平台不创建跨进程锁文件
    assert not (tmp_path / "security.json.rotation.lock").exists()


def _install_lock_in_mode_change(monkeypatch, path, first_cfg, second_cfg):
    real_read = rot._read_config
    seq = iter([(copy.deepcopy(first_cfg), True), (copy.deepcopy(second_cfg), True)])

    def fake_read(p):
        if os.path.abspath(str(p)) == os.path.abspath(str(path)):
            try:
                return next(seq)
            except StopIteration:
                return real_read(p)
        return real_read(p)

    monkeypatch.setattr(rot, "_read_config", fake_read)


def test_run_due_single_host_lock_in_mode_change_aborts_without_write(tmp_path, monkeypatch, _fake_leader):
    first = _base_cfg(mode="single_host", admin_enabled=False, llm_enabled=False)
    first["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    second = copy.deepcopy(first)
    second["key_rotation"]["mode"] = "shared"
    path = _write_config(tmp_path / "security.json", first)
    before = path.read_bytes()
    _install_lock_in_mode_change(monkeypatch, path, first, second)

    with pytest.raises(rot.RotationError, match="mode"):
        rot.run_due_rotations(now=NOW, config_path=path)

    assert path.read_bytes() == before
    assert _fake_leader.acquire_calls == []
    assert not (tmp_path / "security.json.bak-key-rotation").exists()

    # 锁内变为非法 mode 同样中止
    first2 = _base_cfg(mode="single_host", admin_enabled=False, llm_enabled=False)
    first2["jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    second2 = copy.deepcopy(first2)
    second2["key_rotation"]["mode"] = "bogus"
    path2 = _write_config(tmp_path / "invalid.json", first2)
    before2 = path2.read_bytes()
    _install_lock_in_mode_change(monkeypatch, path2, first2, second2)
    with pytest.raises(rot.RotationError, match="mode"):
        rot.run_due_rotations(now=NOW, config_path=path2)
    assert path2.read_bytes() == before2
    assert _fake_leader.acquire_calls == []


def test_manual_single_host_lock_in_mode_change_aborts_without_write(tmp_path, monkeypatch, _fake_leader):
    # --rotate 路径
    first = _base_cfg(mode="single_host", admin_enabled=False, llm_enabled=False)
    second = copy.deepcopy(first)
    second["key_rotation"]["mode"] = "shared"
    path = _write_config(tmp_path / "rotate.json", first)
    before = path.read_bytes()
    _install_lock_in_mode_change(monkeypatch, path, first, second)
    with pytest.raises(rot.RotationError, match="mode"):
        rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert path.read_bytes() == before
    assert _fake_leader.acquire_calls == []

    # --prune 路径
    first2 = _base_cfg(mode="single_host", admin_enabled=False, llm_enabled=False)
    first2["jwt"]["retire_after"] = {"j_old": "2025-12-01T00:00:00Z"}
    second2 = copy.deepcopy(first2)
    second2["key_rotation"]["mode"] = "shared"
    path2 = _write_config(tmp_path / "prune.json", first2)
    before2 = path2.read_bytes()
    _install_lock_in_mode_change(monkeypatch, path2, first2, second2)
    with pytest.raises(rot.RotationError, match="mode"):
        rot.prune_domain("jwt", now=NOW, config_path=path2)
    assert path2.read_bytes() == before2
    assert _fake_leader.acquire_calls == []


def test_shared_prune_noop_does_not_acquire_leader_or_create_lockfile(tmp_path, _fake_leader):
    cfg = _shared_cfg(propagation_seconds=0)  # 无 retire_after，无到期 key
    path = _write_config(tmp_path / "security.json", cfg)
    before = path.read_bytes()

    res = rot.prune_domain("jwt", now=NOW, config_path=path)

    assert res["changed"] is False and res["applied"] is False
    assert res["action"] == "noop"
    assert res["leader"]["required"] is False and res["leader"]["acquired"] is False
    assert _fake_leader.acquire_calls == [] and _fake_leader.release_calls == []
    assert path.read_bytes() == before
    assert not (tmp_path / "security.json.rotation.lock").exists()
    assert not (tmp_path / "security.json.bak-key-rotation").exists()


def test_cli_rotate_wildcard_validates_mode_and_reports_no_pool(tmp_path):
    # 非法 mode + 无池：不能跳过 mode 校验 exit 0（R-09）
    cfg = _base_cfg(mode="bogus", admin_enabled=False, llm_enabled=False)
    cfg["jwt"] = {"secret_keys": "", "kid_current": ""}
    cfg["admin_jwt"] = {"secret_keys": "", "kid_current": ""}
    cfg["llm_broker"] = {"secret_keys": "", "kid_current": ""}
    path = _write_config(tmp_path / "invalid-mode.json", cfg)
    before = path.read_bytes()
    rc, out = _run_cli(["--config", str(path), "--rotate", "--now", NOW, "--json"])
    assert rc == 1 and "mode" in out
    assert path.read_bytes() == before

    # 合法 mode 但全部无池：明确报错 exit 1（不是静默全 skip）
    cfg2 = _base_cfg(mode="single_host", admin_enabled=False, llm_enabled=False)
    cfg2["jwt"] = {"secret_keys": "", "kid_current": ""}
    cfg2["admin_jwt"] = {"secret_keys": "", "kid_current": ""}
    cfg2["llm_broker"] = {"secret_keys": "", "kid_current": ""}
    path2 = _write_config(tmp_path / "no-pool.json", cfg2)
    before2 = path2.read_bytes()
    rc2, out2 = _run_cli(["--config", str(path2), "--rotate", "--now", NOW, "--json"])
    assert rc2 == 1
    assert "轮换池" in out2 or "pool" in out2
    assert path2.read_bytes() == before2

    # 配置缺失
    rc3, out3 = _run_cli(["--config", str(tmp_path / "missing.json"),
                          "--rotate", "--now", NOW, "--json"])
    assert rc3 == 1
    assert "不存在" in out3 or "missing" in out3


def test_status_warns_when_llm_grace_below_ticket_ttl(tmp_path, monkeypatch):
    # 显式 60min < 默认票 TTL 3900s → status 暴露 grace_ttl_error 与 warnings
    cfg = _base_cfg(grace_minutes=60)
    path = _write_config(tmp_path / "short.json", cfg)
    st = rot.rotation_status(now=NOW, config_path=path)
    assert st["warnings"] and "TTL" in st["warnings"][0]
    assert "宽限" in st["domains"]["llm_broker"]["grace_ttl_error"]

    # 默认按票 TTL+5min 推导为 70min → 无告警
    cfg2 = _base_cfg()
    cfg2["key_rotation"]["domains"]["llm_broker"].pop("grace_minutes", None)
    path2 = _write_config(tmp_path / "default.json", cfg2)
    st2 = rot.rotation_status(now=NOW, config_path=path2)
    assert st2["warnings"] == []
    assert st2["domains"]["llm_broker"]["grace_ttl_error"] == ""

    # 任务超时调大后默认值随之放大（7200+300+300=7800s=130min）；显式 90min 则不足
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
    st3 = rot.rotation_status(now=NOW, config_path=path2)
    assert st3["warnings"] == []
    assert st3["domains"]["llm_broker"]["grace_seconds"] == 7800
    cfg4 = _base_cfg(grace_minutes=90)
    path4 = _write_config(tmp_path / "short90.json", cfg4)
    st4 = rot.rotation_status(now=NOW, config_path=path4)
    assert st4["warnings"] and "TTL" in st4["warnings"][0]


@pytest.mark.skipif(os.name == "nt", reason="POSIX uid/gid/chown 语义（Windows 跳过属主保留）")
def test_atomic_write_preserves_owner_or_fails_closed(tmp_path, monkeypatch):
    real_owner = rot._existing_owner
    owner_map: dict[str, tuple[int, int]] = {}

    def fake_owner(p):
        key = os.path.realpath(os.path.abspath(str(p)))
        if key in owner_map:
            return owner_map[key]
        return real_owner(p)

    monkeypatch.setattr(rot, "_existing_owner", fake_owner)
    base_uid = os.getuid() if hasattr(os, "getuid") else 0
    base_gid = os.getgid() if hasattr(os, "getgid") else 0
    foreign = (((base_uid + 1) % 60000) or 1, ((base_gid + 1) % 60000) or 1)

    # 成功：chown 临时文件到目标原属主，再 replace
    path = _write_config(tmp_path / "ok.json", _base_cfg())
    owner_map[os.path.realpath(os.path.abspath(str(path)))] = foreign
    chown_calls: list[tuple[str, int, int]] = []

    def recording_chown(p, uid, gid):
        chown_calls.append((str(p), uid, gid))

    monkeypatch.setattr(rot.os, "chown", recording_chown)
    res = rot.rotate_domain("jwt", now=NOW, config_path=path)
    assert res["applied"]
    assert chown_calls and all(
        (uid, gid) == foreign for _, uid, gid in chown_calls)
    assert any(".tmp-" in p for p, _, _ in chown_calls)  # 对临时文件 chown 后再 replace
    assert _read_config(path)["jwt"]["kid_current"] == res["new_kid"]

    # 失败：非 root/无法保留属主 → fail-closed，不替换原文件、不改 current
    path2 = _write_config(tmp_path / "fail.json", _base_cfg())
    before2 = path2.read_bytes()
    owner_map[os.path.realpath(os.path.abspath(str(path2)))] = foreign

    def deny_chown(p, uid, gid):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(rot.os, "chown", deny_chown)
    with pytest.raises(rot.RotationError, match="属主"):
        rot.rotate_domain("jwt", now=NOW, config_path=path2)
    assert path2.read_bytes() == before2
    assert not [p.name for p in tmp_path.iterdir() if ".tmp-" in p.name]

    # 不支持 chown 的文件系统：跳过属主保留，正常写入（文档边界）
    path3 = _write_config(tmp_path / "unsupported.json", _base_cfg())
    owner_map[os.path.realpath(os.path.abspath(str(path3)))] = foreign

    def unsupported_chown(p, uid, gid):
        raise OSError(errno.ENOSYS, "Function not implemented")

    monkeypatch.setattr(rot.os, "chown", unsupported_chown)
    res3 = rot.rotate_domain("jwt", now=NOW, config_path=path3)
    assert res3["applied"]
    assert _read_config(path3)["jwt"]["kid_current"] == res3["new_kid"]


def test_invalid_pending_discard_removes_staged_kid_from_pool(tmp_path, _fake_leader):
    """pending 失效被丢弃时，staged kid 必须从池中移除，不得留下永久有效孤儿密钥。"""
    cfg = _staged_cfg(propagation_seconds=0)
    # kid_current 被改（与 pending_old_kid 不一致）→ pending 非法，走清理分支
    cfg["jwt"]["kid_current"] = "j_old"
    path = _write_config(tmp_path / "security.json", cfg)
    before_has_staged = "j_pending" in _pool(_read_config(path)["jwt"])
    assert before_has_staged is True

    with pytest.raises(rot.RotationError, match="kid_current"):
        rot.run_due_rotations(now=NOW, config_path=path)

    data = _read_config(path)
    jwt = data["jwt"]
    pool = _pool(jwt)
    assert jwt["kid_current"] == "j_old"
    assert "j_pending" not in pool, "失效 pending 的 staged kid 不得留在验签池"
    assert set(pool) == {"j_old", "j_cur"}
    assert "j_pending" not in (jwt.get("retire_after") or {})
    assert all(k not in jwt for k in ("pending_kid", "pending_since", "pending_old_kid"))


def test_single_host_rotate_drops_legacy_pending_kid(tmp_path):
    """配置遗留 shared pending 后切回单机原子轮换：旧 staged kid 必须被清理。"""
    cfg = _staged_cfg(propagation_seconds=0)
    cfg["key_rotation"]["mode"] = "single_host"
    path = _write_config(tmp_path / "security.json", cfg)
    assert "j_pending" in _pool(_read_config(path)["jwt"])

    res = rot.rotate_domain("jwt", now=NOW, config_path=path)

    data = _read_config(path)
    jwt = data["jwt"]
    pool = _pool(jwt)
    assert res["rotated"] is True
    assert "j_pending" not in pool, "单机轮换清理 pending 时不得遗留旧 staged kid"
    assert jwt["kid_current"] == res["new_kid"]
    assert all(k not in jwt for k in ("pending_kid", "pending_since", "pending_old_kid"))


def test_shared_domain_error_does_not_block_other_domains(tmp_path, _fake_leader):
    """shared 模式下单域 pending 非法报错，不得阻断其它到期域的轮换（收尾仍上抛错误）。"""
    cfg = _base_cfg(mode="shared", jwt_enabled=True, admin_enabled=True,
                    llm_enabled=False, propagation_seconds=0)
    cfg["jwt"]["secret_keys"] = (
        f"j_old:{JWT_OLD_SECRET},j_cur:{JWT_CUR_SECRET},j_pending:{PENDING_SECRET}")
    cfg["jwt"]["kid_current"] = "j_cur"
    cfg["jwt"]["pending_kid"] = "j_pending"
    cfg["jwt"]["pending_since"] = NOW
    cfg["jwt"]["pending_old_kid"] = "jX"  # 与 kid_current 不一致 → pending 非法
    cfg["admin_jwt"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path = _write_config(tmp_path / "security.json", cfg)

    with pytest.raises(rot.RotationError, match="jwt"):
        rot.run_due_rotations(now=NOW, config_path=path)

    data = _read_config(path)
    # 失败域：pending 清理 + staged kid 移除
    assert "j_pending" not in _pool(data["jwt"])
    assert all(k not in data["jwt"] for k in ("pending_kid", "pending_since", "pending_old_kid"))
    # 其它到期域：正常完成两阶段轮换
    assert data["admin_jwt"]["kid_current"] != "a_cur"
    assert data["admin_jwt"]["kid_current"].startswith("aj")
    assert data["admin_jwt"]["retire_after"].get("a_cur")
    assert len(_fake_leader.release_calls) >= 1


def test_rotation_status_reports_shared_backend_warning(tmp_path, monkeypatch):
    """shared 模式在非共享 MySQL 后端时必须在 status/CLI 暴露跨机安全告警。"""
    from src.kernel import mysql_compat
    cfg = _shared_cfg(propagation_seconds=0)
    path = _write_config(tmp_path / "security.json", cfg)

    monkeypatch.setattr(mysql_compat, "get_db_backend", lambda: "sqlite")
    sqlite_status = rot.rotation_status(now=NOW, config_path=path)
    assert "sqlite" in sqlite_status["shared_backend_warning"]
    assert "key_rotation.enabled=false" in sqlite_status["shared_backend_warning"]

    monkeypatch.setattr(mysql_compat, "get_db_backend", lambda: "mysql")
    mysql_status = rot.rotation_status(now=NOW, config_path=path)
    assert mysql_status["shared_backend_warning"] == ""

    cfg_single = _base_cfg(mode="single_host", propagation_seconds=0)
    path_single = _write_config(tmp_path / "single.json", cfg_single)
    monkeypatch.setattr(mysql_compat, "get_db_backend", lambda: "sqlite")
    single_status = rot.rotation_status(now=NOW, config_path=path_single)
    assert single_status["shared_backend_warning"] == ""


def test_llm_broker_default_grace_derives_from_token_ttl(monkeypatch):
    """省略 grace 时默认宽限 = 票 TTL + 余量；随 RUNTIME_TASK_TIMEOUT 同步增长。"""
    from src.kernel.llm_ticket_ttl import llm_ticket_ttl_seconds
    monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
    policy = rot._parse_rotation_policy({"key_rotation": {"domains": {"llm_broker": {}}}})
    dp = policy["domains"]["llm_broker"]
    assert llm_ticket_ttl_seconds() == 3900
    assert dp["grace_seconds"] == 4200, "默认宽限必须覆盖最大票 TTL 并留余量"
    assert dp["grace_ttl_error"] == ""

    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
    policy2 = rot._parse_rotation_policy({"key_rotation": {"domains": {"llm_broker": {}}}})
    dp2 = policy2["domains"]["llm_broker"]
    assert llm_ticket_ttl_seconds() == 7500
    assert dp2["grace_seconds"] == 7800
    assert dp2["grace_ttl_error"] == ""


def test_llm_broker_short_grace_rejected_on_rotate(tmp_path, _fake_leader):
    """显式 grace_minutes*60 < 票 TTL：拒绝 llm_broker 轮换并给出可操作错误。"""
    cfg = _base_cfg(grace_minutes=60)
    path = _write_config(tmp_path / "single.json", cfg)
    with pytest.raises(rot.RotationError, match="宽限.*票据 TTL"):
        rot.rotate_domain("llm_broker", now=NOW, config_path=path)
    assert _read_config(path)["llm_broker"]["kid_current"] == "b_cur", "拒绝轮换不得改配置"

    # shared 自动轮换同样拒绝（单域失败隔离后合并上抛）
    cfg2 = _base_cfg(mode="shared", jwt_enabled=False, admin_enabled=False,
                     llm_enabled=True, grace_minutes=60, propagation_seconds=0)
    cfg2["llm_broker"]["last_rotated_at"] = "2025-11-01T00:00:00Z"
    path2 = _write_config(tmp_path / "shared.json", cfg2)
    with pytest.raises(rot.RotationError, match="宽限.*票据 TTL"):
        rot.run_due_rotations(now=NOW, config_path=path2)
    assert _read_config(path2)["llm_broker"]["kid_current"] == "b_cur"

    status = rot.rotation_status(now=NOW, config_path=path2)
    assert "宽限" in status["domains"]["llm_broker"]["grace_ttl_error"]


