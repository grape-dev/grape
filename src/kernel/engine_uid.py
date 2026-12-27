from __future__ import annotations

import json
import uuid

GRAPE_ENGINE_UID_NAMESPACE = uuid.UUID("7c1f4a9e-2b6d-4e83-9f0a-5d8c3b21e647")

_UID_RE_HEX = "0-9a-f"


def _norm(part) -> str:
    if part is None:
        return ""
    return str(part).strip().lower()


def _cloud_anchor_present(engine_type: str, provider_id: str, template_id: str,
                          provider_uid: str = "", template_uid: str = "") -> bool:
    return any(((engine_type or "").strip(), (provider_id or "").strip(),
                (template_id or "").strip(), (provider_uid or "").strip(),
                (template_uid or "").strip()))


def _norm_uid(value) -> str:
    return "" if value is None else str(value).strip().lower()


def _runtime_info_anchor_source(rt: dict) -> dict:
    raw = rt.get("runtime_info")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return obj if isinstance(obj, dict) else {}
    return {}


def cloud_anchor_from_runtime_info(rt: dict) -> tuple:
    if not isinstance(rt, dict):
        return ("", "", "", "", "")
    _ri = _runtime_info_anchor_source(rt)

    def _pick(*keys):
        for _src in (rt, _ri):
            for _k in keys:
                _v = _src.get(_k)
                if _v is not None and str(_v).strip() != "":
                    return _v
        return None

    engine_type = _pick("engine_type", "engine")
    template_id = _pick("template_id", "template_db_id")
    provider_id = _pick("provider_id")
    return (
        "" if engine_type is None else str(engine_type).strip(),
        "" if provider_id is None else str(provider_id).strip(),
        "" if template_id is None else str(template_id).strip(),
        _norm_uid(_pick("provider_uid")),
        _norm_uid(_pick("template_uid")),
    )


def derive_engine_uid(credential_uid: str, name: str, scope: str,
                      owner_id: str, host_name: str = "",
                      engine_type: str = "", provider_id: str = "",
                      template_id: str = "", provider_uid: str = "",
                      template_uid: str = "") -> str:
    if (provider_uid or "").strip() and (template_uid or "").strip():
        key = "|".join((
            _norm(credential_uid),
            _norm(engine_type),
            _norm(scope),
            _norm(owner_id),
            _norm(host_name),
            _norm_uid(provider_uid),
            _norm_uid(template_uid),
        ))
    elif _cloud_anchor_present(engine_type, provider_id, template_id):
        key = "|".join((
            _norm(credential_uid),
            _norm(engine_type),
            _norm(scope),
            _norm(owner_id),
            _norm(host_name),
            _norm(provider_id),
            _norm(template_id),
        ))
    else:
        key = "|".join((
            _norm(credential_uid),
            _norm(name),
            _norm(scope),
            _norm(owner_id),
            _norm(host_name),
        ))
    return str(uuid.uuid5(GRAPE_ENGINE_UID_NAMESPACE, key))


def new_credential_uid() -> str:
    return str(uuid.uuid4())


def is_uid_str(value) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip().lower()
    if len(v) != 36:
        return False
    try:
        return str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False
