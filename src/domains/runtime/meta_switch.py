from src.domains.runtime.public import get_meta_value_any, set_meta_value_any
from src.kernel.config import log

_TRUE = ("1", "true", "on", "yes")
_FALSE = ("0", "false", "off", "no")


def _read(key: str) -> str:
    try:
        return str(get_meta_value_any(key) or "").strip()
    except Exception as exc:
        log.warning(f"meta-switch: read failed {key}: {exc}")
        return ""


def _write(key: str, value: str) -> None:
    set_meta_value_any(key, value)
    if _read(key) != str(value).strip():
        raise RuntimeError(f"meta-switch: write not persisted ({key})")


def parse(raw: str):
    value = str(raw or "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def repo_key(prefix: str, repo: str) -> str:
    return f"{prefix}:repo:{repo}"


def scene_key(prefix: str, scene_id: str) -> str:
    return f"{prefix}:scene:{scene_id}"


def get_repo(prefix: str, repo: str):
    return parse(_read(repo_key(prefix, repo)))


def set_repo(prefix: str, repo: str, enabled: bool) -> None:
    _write(repo_key(prefix, repo), "1" if enabled else "0")


def get_scene(prefix: str, scene_id: str):
    if not scene_id:
        return None
    return parse(_read(scene_key(prefix, scene_id)))


def set_scene(prefix: str, scene_id: str, enabled: bool) -> None:
    if not scene_id:
        raise ValueError("scene_id 不能为空")
    _write(scene_key(prefix, scene_id), "1" if enabled else "0")


def is_enabled(prefix: str, repo: str, scene_id: str = "", default: bool = True) -> bool:
    repo_value = get_repo(prefix, repo)
    if repo_value is not None:
        return bool(repo_value)
    scene_value = get_scene(prefix, scene_id)
    if scene_value is not None:
        return bool(scene_value)
    return bool(default)

def snapshot(prefix: str, repo: str, scene_id: str = "", default: bool = True) -> dict:
    _scene = (scene_id or "").strip()
    return {
        "repo_key": repo,
        "repo_enabled": get_repo(prefix, repo),
        "scene_id": _scene,
        "scene_enabled": get_scene(prefix, _scene) if _scene else None,
        "effective_enabled": is_enabled(prefix, repo, _scene, default=default),
    }


def save(prefix: str, repo: str, scene_id: str, enabled: bool, label: str) -> dict:
    _scene = (scene_id or "").strip()
    scope = "scene" if _scene else "repo"
    setter = set_scene if _scene else set_repo
    getter = get_scene if _scene else get_repo
    getter_arg = _scene if _scene else repo
    level = "场景级" if _scene else "仓库级"
    try:
        setter(prefix, getter_arg, enabled)
        saved = getter(prefix, getter_arg)
    except Exception as exc:
        raise RuntimeError(f"{level}{label}开关保存失败：{exc}")
    if saved != enabled:
        raise RuntimeError(f"{level}{label}开关保存失败（落库值未改变），请稍后重试")
    out = {"ok": True, "scope": scope}
    if _scene:
        out["scene_id"] = _scene
    else:
        out["repo_key"] = repo
    out["enabled"] = saved
    return out

