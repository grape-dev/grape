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
    assert len(out["junk_0"]) == _ENV_VIS_MAX_STR
    for v in out.values():
        if isinstance(v, str):
            assert len(v) <= _ENV_VIS_MAX_STR
        elif isinstance(v, list):
            assert len(v) <= 20 and all(len(str(i)) <= 60 for i in v)


def test_small_payload_untouched():
    ev = {"backend": "aishell", "verdict": "ok", "ready": True,
          "missing": ["GRAPE_TASK_ENV_FILE"], "at": 1.5}
    out = _shrink_env_visibility(ev)
    assert out == ev
    assert _shrink_env_visibility(None) == {}
