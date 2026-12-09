"""install-status 下发日志 tail：页面不能只剩 "install-worker.sh exit code 1"。

2026-12-07 实案：失败真因在 `grape_t_install_records.log_excerpt` 里，而页面轮询的
接口只 select 了 `failure_reason`，于是页面只显示通用壳。这里把「尾 8 行、仅终态
失败、成功不带」钉成用例。
"""
import contextlib

from src.domains.mgmt.routes import devbox


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def execute(self, *_a, **_kw):
        return self

    def fetchone(self):
        return self._row


def _patch_db(monkeypatch, row):
    from src.kernel import session_manager as sm
    c = _FakeCursor(row)
    monkeypatch.setattr(sm, "db", type("D", (), {"cursor": staticmethod(lambda: c)})(),
                        raising=False)
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext(), raising=False)
    monkeypatch.setattr(devbox, "_relay_base", lambda: None, raising=False)


def test_failed_record_carries_last_eight_log_lines(monkeypatch):
    excerpt = "\n".join([f"[install-worker] step {i}" for i in range(12)])
    _patch_db(monkeypatch, (3, "failed", "devbox-1", "[install-worker] Error: whoami unreachable",
                            excerpt, "154-pull", "devbox-cred-1"))
    out = devbox.devbox_credentials_install_status({"username": "zj"})["record"]
    assert out["failure_reason"].startswith("[install-worker] Error:")
    lines = out["log_excerpt"].splitlines()
    assert len(lines) == 8                       # 尾 8 行，不是整段
    assert lines[-1] == "[install-worker] step 11"
    assert lines[0] == "[install-worker] step 4"


def test_succeeded_record_omits_reason_and_log(monkeypatch):
    _patch_db(monkeypatch, (4, "succeeded", "devbox-1", "", "[install-worker] ok", "154-pull", "devbox-cred-1"))
    out = devbox.devbox_credentials_install_status({"username": "zj"})["record"]
    assert out["failure_reason"] == "" and out["log_excerpt"] == ""


def test_no_record_shape_stays(monkeypatch):
    _patch_db(monkeypatch, None)
    assert devbox.devbox_credentials_install_status({"username": "zj"}) == {"record": None}

def test_succeeded_record_carries_credential_name(monkeypatch):
    """安装完成回显展示凭据名（12-08 裁定）：install-status 须下发 credential_name
    （经 runtime.public 具名读补列，凭据吊销后仍可显示）。"""
    _patch_db(monkeypatch, (5, "succeeded", "", "", "", "154-pull", 9))
    monkeypatch.setattr(
        "src.domains.runtime.public.read_one_any",
        lambda name, params: ("devbox-cred-9", "user"))
    out = devbox.devbox_credentials_install_status({"username": "zj"})["record"]
    assert out["credential_name"] == "devbox-cred-9"
    assert out["device_name"] == ""  # 设备名可为空——回显不依赖它


def test_succeeded_record_survives_cred_seam_failure(monkeypatch):
    """凭据名补列失败不炸轮询（display-only 降级为空名并留 warning 线索）。"""
    _patch_db(monkeypatch, (5, "succeeded", "", "", "", "154-pull", 9))
    def _boom(name, params):
        raise RuntimeError("cross-db shadow")
    monkeypatch.setattr("src.domains.runtime.public.read_one_any", _boom)
    out = devbox.devbox_credentials_install_status({"username": "zj"})["record"]
    assert out["credential_name"] == ""
