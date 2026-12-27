#!/usr/bin/env python3
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from obs_credentials import apply_runtime_obs_env

os.environ["OBS_ENABLED"] = "true"
os.environ["OBS_BUCKET"] = "obs-grape-dev-file"
os.environ["OBS_ENDPOINT"] = "https://obs.cn-north-4.myhuaweicloud.com"
os.environ["OBS_PREFIX"] = "grape/test"
apply_runtime_obs_env()
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.domains.runtime.storage import get_storage, reset_storage, skill_key, parse_skill_key

reset_storage()
storage = get_storage()
assert storage is not None and storage.backend_name() == "obs", "ObsStorage 未启用"

PROBE_KEY = "__probe__/connectivity.txt"
try:
    storage.save_bytes(PROBE_KEY, b"grape-obs-probe-123")
    print("[1] save_bytes OK")

    data = storage.read_bytes(PROBE_KEY)
    assert data == b"grape-obs-probe-123", f"read mismatch: {data!r}"
    print("[2] read_bytes OK")

    assert storage.exists(PROBE_KEY) is True
    print("[3] exists OK")

    url = storage.temporary_url(PROBE_KEY, expires=300)
    assert url.startswith("https://") and "grape/test/__probe__" in url
    print("[4] temporary_url OK ->", url[:110])

    tmp = "/tmp/obs_probe_stream.txt"
    with open(tmp, "wb") as f:
        f.write(b"stream-probe")
    storage.save_stream("__probe__/stream.txt", tmp)
    assert storage.read_bytes("__probe__/stream.txt") == b"stream-probe"
    print("[5] save_stream OK")

    keys = storage.list_keys("__probe__")
    assert len(keys) == 2 and all(k.startswith("__probe__/") for k in keys), keys
    print("[6] list_keys OK ->", keys)

    k = skill_key("custom", "123", "hello-skill", 2)
    info = parse_skill_key(k)
    assert info["skill_name"] == "hello-skill" and info["version"] == 2, info
    print("[7] skill_key OK ->", k)

    n = storage.delete_prefix("__probe__")
    assert n == 2 and storage.list_keys("__probe__") == [], f"cleanup failed: {n}"
    print("[8] delete_prefix OK（清理完成，桶内无残留）")

    print("\n=== ObsStorage 连通性验证全部通过（测试桶 obs-grape-dev-file）===")
except Exception as e:
    try:
        storage.delete_prefix("__probe__")
    except Exception:
        pass
    print(f"FAILED: {e}")
    sys.exit(1)
