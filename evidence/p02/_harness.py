"""Issue #5430 证据脚本公共脚手架（in-process TestClient + 内存存储 + 临时库）。

证据脚本（repro.py / repro2.py）用同一套脚手架做事实测：
- 进程内 FastAPI TestClient（真实路由/依赖/DB 链路，不走网络）；
- 内存 StorageBackend 替换对象存储（不触真实 OBS，包内容可回读校验）；
- 临时 SQLite 库（启动期自动建表），脚本结束清理，不污染仓库 data/。
"""
import io
import os
import sys
import tempfile
import uuid
import zipfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO_ROOT)

_TMP_DB_DIR = tempfile.mkdtemp(prefix="issue5430-evidence-")
os.environ["DEVOPS_DB_PATH"] = os.environ.get(
    "ISSUE5430_DB", os.path.join(_TMP_DB_DIR, "evidence.db"))

from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.domains.runtime.storage import StorageBackend  # noqa: E402
import src.domains.runtime.storage as storage_mod  # noqa: E402


class FakeStorage(StorageBackend):
    """内存对象存储（与 tests/mgmt/test_plugin_upload.py 同构）。"""

    def __init__(self):
        self.objects = {}

    def backend_name(self):
        return "obs"

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def save_stream(self, key, source):
        with open(source, "rb") as f:
            self.objects[key] = f.read()
        return key

    def read_bytes(self, key):
        return self.objects.get(key)

    def read_file(self, key, local_path):
        data = self.objects.get(key)
        if data is None:
            return False
        os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
        with open(local_path, "wb") as f:
            f.write(data)
        return True

    def exists(self, key):
        return key in self.objects

    def list_keys(self, prefix):
        return [k for k in self.objects if k.startswith(prefix)]

    def delete_object(self, key):
        return self.objects.pop(key, None) is not None

    def delete_prefix(self, prefix):
        keys = [k for k in self.objects if k.startswith(prefix)]
        for k in keys:
            self.objects.pop(k, None)
        return len(keys)

    def temporary_url(self, key, expires=300):
        return f"https://obs.test/{key}?expires={expires}"


def make_client():
    """返回 (client, headers, fake_storage)：独立测试账号 + 内存存储。"""
    fake = FakeStorage()
    storage_mod._plugin_test_fake = fake
    storage_mod.get_storage = lambda: fake
    storage_mod.reset_storage()

    from src.domains.mgmt.auth.grape_account_db import (
        create_grape_account, get_grape_account_by_username)
    uname = f"ev5430_{uuid.uuid4().hex[:8]}"
    account = create_grape_account(uname, "", "test123") or get_grape_account_by_username(uname)
    if not account:
        raise RuntimeError(f"create_grape_account({uname}) 失败")
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    token = create_access_token(
        account["id"], account["username"], get_token_version(account["id"]))
    headers = {"Authorization": f"Bearer {token}"}
    cleanup = {"owner_id": str(account["id"])}
    return TestClient(app), headers, fake, cleanup


def cleanup(cleanup_ctx):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        rows = db.execute(
            "SELECT name FROM grape_t_plugin WHERE scope='user' AND owner_id=?",
            (cleanup_ctx["owner_id"],)).fetchall()
        names = [r[0] for r in rows]
        db.execute("DELETE FROM grape_t_plugin WHERE scope='user' AND owner_id=?",
                   (cleanup_ctx["owner_id"],))
        for n in names:
            db.execute("DELETE FROM grape_t_plugin_registry WHERE name=?", (n,))
        db.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE 'ev5430-%'")
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'ev5430-%'")
        db.commit()


def zip_package(root, files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(f"{root}/{rel}", content)
    return buf.getvalue()


def upload(client, headers, name, zip_bytes):
    return client.post("/api/plugins/upload",
                       files={"file": (f"{name}.zip", zip_bytes, "application/zip")},
                       data={"scope": "user"}, headers=headers)


def detail(client, headers, plugin_id):
    return client.get(f"/api/plugins/by-id/{plugin_id}", headers=headers)


class Evidence:
    """逐条打印 PASS/FAIL，并在结尾以退出码体现整体结论。"""

    def __init__(self, title):
        self.title = title
        self.failures = []
        print(f"=== {title} ===")

    def check(self, label, ok, detail=""):
        print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            self.failures.append(label)
        return ok

    def finish(self):
        if self.failures:
            print(f"\nFAILED ({len(self.failures)}): " + "; ".join(self.failures))
            return 1
        print("\nALL CHECKS PASSED")
        return 0