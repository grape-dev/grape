#!/usr/bin/env python3
import json
import os

RELEASE_CONFIG = os.environ.get("GRAPE_RELEASE_OBS_CONFIG", "/etc/grape/release-obs.json")
RELEASE_ENV_FILE = os.environ.get("GRAPE_RELEASE_OBS_ENV", "/etc/grape/release-obs.env")
RUNTIME_ENV_FILE = os.environ.get("GRAPE_ENV_FILE", "/etc/grape/grape.env")


def _parse_env_file(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        return {}
    except Exception:
        return {}
    return out


def _release_credentials() -> tuple:
    ak = (os.environ.get("OBS_RELEASE_AK") or "").strip()
    sk = (os.environ.get("OBS_RELEASE_SK") or "").strip()
    if ak and sk:
        return ak, sk
    try:
        with open(RELEASE_CONFIG, encoding="utf-8") as fh:
            data = json.load(fh)
        ak = ak or (data.get("ak") or data.get("access_key") or "").strip()
        sk = sk or (data.get("sk") or data.get("secret_key") or "").strip()
        if ak and sk:
            return ak, sk
    except FileNotFoundError:
        pass
    except Exception:
        pass
    env = _parse_env_file(RELEASE_ENV_FILE)
    ak = ak or (env.get("OBS_RELEASE_AK") or env.get("OBS_ACCESS_KEY") or "").strip()
    sk = sk or (env.get("OBS_RELEASE_SK") or env.get("OBS_SECRET_KEY") or "").strip()
    return ak, sk


def release_obs_credentials() -> tuple:
    ak, sk = _release_credentials()
    if not (ak and sk):
        raise RuntimeError(
            "缺少 obs-grape-release 上传凭据。请任选其一：\n"
            "  1) 导出环境变量 OBS_RELEASE_AK / OBS_RELEASE_SK；\n"
            f"  2) 提供非入库配置 {RELEASE_CONFIG}（JSON: {{\"ak\": \"...\", \"sk\": \"...\"}}）"
            f" 或 {RELEASE_ENV_FILE}（OBS_RELEASE_AK=… / OBS_RELEASE_SK=…）。\n"
            "禁止把 AK/SK 明文写回脚本或任何入库文件（见 scripts/check-secrets.py）。"
        )
    return ak, sk


def runtime_obs_env() -> dict:
    env = {}
    for key in ("OBS_ENABLED", "OBS_BUCKET", "OBS_ENDPOINT", "OBS_ACCESS_KEY",
                "OBS_SECRET_KEY", "OBS_PREFIX", "OBS_URL_EXPIRES"):
        v = (os.environ.get(key) or "").strip()
        if v:
            env[key] = v
    if env.get("OBS_ACCESS_KEY") and env.get("OBS_SECRET_KEY"):
        return env
    file_env = _parse_env_file(RUNTIME_ENV_FILE)
    for key, v in file_env.items():
        if key.startswith("OBS_"):
            env.setdefault(key, v)
    return env


def apply_runtime_obs_env() -> dict:
    env = runtime_obs_env()
    os.environ.setdefault("OBS_ENABLED", "true")
    for k, v in env.items():
        os.environ[k] = v
    if not (os.environ.get("OBS_ACCESS_KEY") and os.environ.get("OBS_SECRET_KEY")):
        raise RuntimeError(
            "缺少 OBS 运行桶凭据。请导出 OBS_ACCESS_KEY / OBS_SECRET_KEY，"
            f"或提供 {RUNTIME_ENV_FILE}（OBS_ACCESS_KEY=… / OBS_SECRET_KEY=…）。"
        )
    return env
