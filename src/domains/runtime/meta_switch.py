# -*- coding: utf-8 -*-
"""仓库级 / 场景级开关（meta 键 + 三级优先级）。

开关是运维止血面：写失败必须立刻炸，读失败必须落到「未配置」而不是猜测值，
否则一次静默失败就变成「关不掉」或「悄悄关掉」。仓库级优先于场景级，最后落默认值。
"""
from src.domains.runtime.public import get_meta_value_any, set_meta_value_any
from src.kernel.config import log

_TRUE = ("1", "true", "on", "yes")
_FALSE = ("0", "false", "off", "no")


def _read(key: str) -> str:
    try:
        return str(get_meta_value_any(key) or "").strip()
    except Exception as exc:  # noqa: BLE001 - 读失败按未配置（调用方走默认值）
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
    """仓库级优先 → 场景级 → 默认值。"""
    repo_value = get_repo(prefix, repo)
    if repo_value is not None:
        return bool(repo_value)
    scene_value = get_scene(prefix, scene_id)
    if scene_value is not None:
        return bool(scene_value)
    return bool(default)

def snapshot(prefix: str, repo: str, scene_id: str = "", default: bool = True) -> dict:
    """开关现状（管理端 GET 响应体，形状固定，两个开关共用）。

    ``default`` 必须与开关自身的生效判据一致（自动收口默认关、sre 豁免默认开），
    否则未配置时这里给出的生效值会和真正的 gate 相反。
    """
    _scene = (scene_id or "").strip()
    return {
        "repo_key": repo,
        "repo_enabled": get_repo(prefix, repo),
        "scene_id": _scene,
        "scene_enabled": get_scene(prefix, _scene) if _scene else None,
        "effective_enabled": is_enabled(prefix, repo, _scene, default=default),
    }


def save(prefix: str, repo: str, scene_id: str, enabled: bool, label: str) -> dict:
    """写开关并回读自检，返回管理端 PUT 响应体。

    ``label`` 是给运维看的开关名（如「自动收口」），拼进失败文案；写入失败或
    落库值未改变一律抛 ``RuntimeError``，由调用方映射成 400——不允许静默成功。
    """
    _scene = (scene_id or "").strip()
    scope = "scene" if _scene else "repo"
    setter = set_scene if _scene else set_repo
    getter = get_scene if _scene else get_repo
    getter_arg = _scene if _scene else repo
    level = "场景级" if _scene else "仓库级"
    try:
        setter(prefix, getter_arg, enabled)
        saved = getter(prefix, getter_arg)
    except Exception as exc:  # noqa: BLE001 - 底层异常统一转成可读失败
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

