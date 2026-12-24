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
    assert len(lines) == 8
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
    _patch_db(monkeypatch, (5, "succeeded", "", "", "", "154-pull", 9))
    monkeypatch.setattr(
        "src.domains.runtime.public.read_one_any",
        lambda name, params: ("devbox-cred-9", "user"))
    out = devbox.devbox_credentials_install_status({"username": "zj"})["record"]
    assert out["credential_name"] == "devbox-cred-9"
    assert out["device_name"] == ""


def test_succeeded_record_survives_cred_seam_failure(monkeypatch):
    _patch_db(monkeypatch, (5, "succeeded", "", "", "", "154-pull", 9))
    def _boom(name, params):
        raise RuntimeError("cross-db shadow")
    monkeypatch.setattr("src.domains.runtime.public.read_one_any", _boom)
    out = devbox.devbox_credentials_install_status({"username": "zj"})["record"]
    assert out["credential_name"] == ""
