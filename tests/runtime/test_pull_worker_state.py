import json
import os
import re
import stat
import sys

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..")))

from src.domains.runtime.engine import pull_worker_state as st

_SCRIPT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..",
                                        "scripts", "install-pull.sh"))


def test_state_dir_keyed_by_credential(monkeypatch):
    monkeypatch.setenv("PULL_WORKER_CREDENTIAL_UID", "35372428-53c0-452a-bd0a-358f81305a4d")
    assert st.state_dir() == "/var/lib/grape/pull-worker/workers/35372428"
    assert st.whoami_cache_path() == \
        "/var/lib/grape/pull-worker/workers/35372428/whoami.json"


def test_two_credentials_do_not_share_state(monkeypatch):
    monkeypatch.setenv("PULL_WORKER_CREDENTIAL_UID", "35372428-aaaa")
    a = st.whoami_cache_path()
    monkeypatch.setenv("PULL_WORKER_CREDENTIAL_UID", "c17e56f0-bbbb")
    b = st.whoami_cache_path()
    assert a != b, f"two credentials share one whoami cache: {a}"


def test_missing_uid_falls_back_to_shared_root(monkeypatch):
    monkeypatch.delenv("PULL_WORKER_CREDENTIAL_UID", raising=False)
    assert st.state_dir() == "/var/lib/grape/pull-worker/workers"


def test_cache_is_0600_and_drops_unknown_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("PULL_WORKER_CREDENTIAL_UID", "35372428-cccc")
    monkeypatch.setattr(st, "STATE_ROOT", str(tmp_path))
    st.write_whoami_cache({"credential_id": 67, "name": "85-local", "cred_type": "pull",
                           "platform": "", "scope": "global", "credential_uid": "3537-x",
                           "token": "rta_leak", "token_hash": "deadbeef"})
    path = st.whoami_cache_path()
    with open(path, encoding="utf-8") as f:
        got = json.load(f)
    assert got["name"] == "85-local" and got["credential_uid"] == "3537-x"
    assert "token" not in got and "token_hash" not in got
    assert "credential_id" not in got
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert st.read_whoami_cache() == got


def test_matches_install_script_layout():
    src = open(_SCRIPT, encoding="utf-8").read()
    m = re.search(r'^STATE_DIR="([^"]+)"', src, re.M)
    assert m, "STATE_DIR not found in install-pull.sh"
    script_dir = m.group(1).replace("$CRED_KEY", "{key}")
    module_dir = os.path.join(st.STATE_ROOT, st.WORKERS_SUBDIR, "{key}")
    assert script_dir == module_dir, (
        f"state dir drifted: install-pull.sh={script_dir} vs pull_worker_state={module_dir}")
