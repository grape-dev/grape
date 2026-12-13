"""Issue #6562：env_visibility 上报载荷的裁剪（路由层）。

worker 上报的 dict 键序不可控；裁剪必须保判据字段，不能因为前面塞满垃圾键就把
``verdict``/``at`` 截掉——那会让落库 JSON 看起来“没有结论”，人工排查和消费者脚本
都会误读。
"""
from __future__ import annotations

import json

from src.domains.runtime.routes.runtime import (
    _ENV_VIS_MAX_KEYS, _ENV_VIS_MAX_STR, _shrink_env_visibility)


def _junk(n: int) -> dict:
    return {f"junk_{i}": "x" * (_ENV_VIS_MAX_STR + 50) for i in range(n)}


def test_verdict_survives_key_flood():
    ev = _junk(_ENV_VIS_MAX_KEYS + 10)
    ev.update({"verdict": "fail", "backend": "dsh", "channel": "GRAPE_AUTH_FILE",
               "channel_ok": False, "ready": False, "at": 1792502400.0})
    out = _shrink_env_visibility(ev)

    assert len(out) <= _ENV_VIS_MAX_KEYS
    for k in ("verdict", "backend", "channel", "channel_ok", "ready", "at"):
        assert out.get(k) == ev[k], k
    assert json.loads(json.dumps(out, ensure_ascii=False))["verdict"] == "fail"
    assert all(len(str(v)) <= _ENV_VIS_MAX_STR + 60 for v in out.values())


def test_small_payload_untouched():
    ev = {"backend": "aishell", "verdict": "ok", "ready": True,
          "missing": ["GRAPE_TASK_ENV_FILE"], "at": 1.5}
    out = _shrink_env_visibility(ev)
    assert out == ev
    assert _shrink_env_visibility(None) == {}