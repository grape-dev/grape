import importlib
import os

from src.kernel.config import log

A1_VALIDATOR_MODULE_ENV = "PLUGIN_L0_VALIDATOR_MODULE"
A1_VALIDATOR_MODULE_DEFAULT = "src.domains.mgmt.plugin_market.l0_entry"

_BUILTIN_REQUIRED_FIELDS = ("name", "version")

_cache_a1 = None


def _load_a1_validator():
    global _cache_a1
    if _cache_a1 is not None:
        return _cache_a1
    module_path = (os.environ.get(A1_VALIDATOR_MODULE_ENV)
                   or A1_VALIDATOR_MODULE_DEFAULT).strip()
    if not module_path:
        return (None, None)
    try:
        mod = importlib.import_module(module_path)
        fn = getattr(mod, "validate_plugin_manifest", None)
        if not callable(fn):
            log.warning(f"插件 L0 适配层：模块 {module_path} 未暴露 validate_plugin_manifest，"
                        f"视为 A1 未合入（走内置降级校验）")
            _cache_a1 = (None, None)
            return _cache_a1
        _cache_a1 = (module_path, mod)
        log.info(f"插件 L0 适配层：已接入 A1 校验器（module={module_path}）")
        return _cache_a1
    except Exception:
        _cache_a1 = (None, None)
        return _cache_a1


def _builtin_validate(manifest, file_names) -> tuple[bool, list[str]]:
    errors = []
    if not isinstance(manifest, dict):
        return (False, ["manifest.json 内容必须是 JSON 对象"])
    for field in _BUILTIN_REQUIRED_FIELDS:
        val = manifest.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"manifest 缺少必填字段 {field}（或类型非字符串）")
    return (not errors, errors)


def _a1_warnings(mod, manifest) -> list:
    fn = getattr(mod, "plugin_warnings", None)
    if not callable(fn):
        return []
    try:
        return list(fn(manifest) or [])
    except Exception as e:
        log.warning(f"插件 L0 适配层：软提示计算异常（忽略）: {e}")
        return []


def validate_plugin_l0(manifest: dict, file_names: list[str]) -> dict:
    module_name, mod = _load_a1_validator()
    if mod is not None:
        try:
            ok, errors = mod.validate_plugin_manifest(manifest, file_names)
            errors = list(errors or [])
            return {"ok": bool(ok) and not errors, "errors": errors,
                    "l0_warnings": _a1_warnings(mod, manifest),
                    "validator": "a1", "degraded": False}
        except Exception as e:
            log.warning(f"插件 L0 适配层：A1 校验器执行异常（fail-closed）: {e}")
            return {"ok": False, "errors": [f"L0 校验器执行异常: {e}"],
                    "l0_warnings": [], "validator": "a1", "degraded": False}
    ok, errors = _builtin_validate(manifest, file_names)
    return {"ok": ok, "errors": errors, "l0_warnings": [],
            "validator": "builtin", "degraded": True}


def l0_degraded_hint() -> str:
    module_path = (os.environ.get(A1_VALIDATOR_MODULE_ENV)
                   or A1_VALIDATOR_MODULE_DEFAULT).strip()
    return (f"L0 校验器（A1 #{1079}）未接入，当前仅启用内置最小校验"
            f"（manifest 结构 + 必填字段）；完整校验待配置 {module_path} 后自动生效")
