from __future__ import annotations

import json
import logging
import os
import shutil
import sys

from src.kernel.scene_custom_env import (
    FIELD_STATUS_INJECTED,
    FIELD_STATUS_NOT_CONFIGURED,
    normalize_declaration,
)

log = logging.getLogger("grape.dispatch_env")

GROUP_DEPLOY = "deploy"
GROUP_ORG = "org"
GROUP_MODEL = "model"
GROUP_RUNTIME = "runtime"

STATUS_INJECTED = FIELD_STATUS_INJECTED
STATUS_DERIVED = FIELD_STATUS_INJECTED
STATUS_MISSING = FIELD_STATUS_NOT_CONFIGURED
STATUS_UNAVAILABLE = FIELD_STATUS_NOT_CONFIGURED

REASON_DERIVED = "derived_from_repo"
REASON_NOT_DERIVABLE = "not_derivable_from_repo"
REASON_ORG_ID_UNAVAILABLE = "org_id_unavailable"
REASON_ORG_ISSUE_NUMBER_MISSING = "org_issue_number_missing"
REASON_MODEL_COMPONENT_MISSING = "model_component_missing"
REASON_INTERPRETER_NOT_EXECUTABLE = "interpreter_not_executable"

AUDIT_ENV_KEY = "GRAPE_DISPATCH_ENV_AUDIT"
DEPLOY_MISSING_KEY = "DEPLOY_ENV_MISSING"
ORG_MISSING_KEY = "ORG_ID_MISSING"
ORG_ISSUE_MISSING_KEY = "ORG_ISSUE_NUMBER_MISSING"
MODEL_MISSING_KEY = "AI_MODELS_IMAGE_MISSING"
PYTHON_UNAVAILABLE_KEY = "GRAPE_PYTHON_UNAVAILABLE"

DEPLOY_VARIABLES = (
    "DEPLOY_APP_NAME",
    "ARTIFACT_SOURCE",
    "GIT_REPO_URL",
    "OUTPUT_DIR",
    "DEPLOY_PATH",
    "BUILD_COMMAND",
)

ORG_PAIR_VARIABLES = ("ORG_ID", "GRAPE_ORG_ID", "ORG_ISSUE_NUMBER")

MODEL_IMAGE_COMPONENTS = (
    ("url", "AI_MODELS_IMAGE_URL"),
    ("model", "AI_MODELS_IMAGE_MODEL"),
    ("key", "AI_MODELS_IMAGE_KEY"),
)
MODEL_IMAGE_JSON_VAR = "AI_MODELS_IMAGE"
MODEL_JSON_VAR = "AI_MODELS"

def _record(name: str, group: str, status: str, reason: str = "",
            is_secret: bool = False) -> dict:
    return {
        "name": name,
        "group": group,
        "status": status,
        "reason_code": reason,
        "is_secret": bool(is_secret),
    }


def infer_declaration_kind(name: str) -> str:
    up = str(name or "").strip().upper()
    if not up:
        return ""
    if up.startswith("DEPLOY_"):
        return GROUP_DEPLOY
    if up in ORG_PAIR_VARIABLES:
        return GROUP_ORG
    if up == MODEL_JSON_VAR or up.startswith(("AI_MODELS_", "AI_MODEL_")):
        return GROUP_MODEL
    return ""


def declaration_kind(name: str, declaration: str = "") -> str:
    kind = normalize_declaration(declaration)
    if kind:
        return kind
    return infer_declaration_kind(name)


def declared_by_group(custom_fields, agent_type: str = "") -> dict:
    groups = {GROUP_DEPLOY: set(), GROUP_ORG: set(),
              GROUP_MODEL: set(), GROUP_RUNTIME: set()}
    from src.kernel.scene_custom_env import normalize_scope
    for field in (custom_fields or []):
        if not isinstance(field, dict):
            continue
        name = str(field.get("name") or "").strip()
        if not name:
            continue
        scope = normalize_scope(field.get("scope"))
        if agent_type and "all" not in scope and agent_type not in scope:
            continue
        kind = declaration_kind(name, field.get("declaration"))
        if kind in groups:
            groups[kind].add(name)
    return groups


def validate_interpreter(path: str) -> bool:
    candidate = str(path or "").strip()
    if not candidate:
        return False
    try:
        return os.path.isfile(candidate) and os.access(candidate, os.X_OK)
    except OSError:
        return False


def _repo_name(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import from_repo_key
        full_name = from_repo_key(repo_key or "")
    except Exception:
        full_name = (repo_key or "").split(":", 1)[-1]
    return full_name.rsplit("/", 1)[-1] if "/" in full_name else full_name


def _repo_git_url(repo_key: str) -> str:
    try:
        from src.domains.runtime.vcs.clone_endpoint import clone_url
        return clone_url(repo_key or "")
    except Exception:
        return ""


def _derive_deploy_value(name: str, repo_key: str) -> str:
    if name == "DEPLOY_APP_NAME":
        return _repo_name(repo_key)
    if name == "ARTIFACT_SOURCE":
        return "git"
    if name == "GIT_REPO_URL":
        return _repo_git_url(repo_key)
    return ""


def deploy_group_active(declared_names, env=None) -> bool:
    if declared_names:
        return True
    if isinstance(env, dict):
        return any(str(key).startswith("DEPLOY_") for key in env)
    return False


def _apply_deploy(env: dict, repo_key: str) -> list:
    records: list = []
    missing: list = []
    for name in DEPLOY_VARIABLES:
        if str(env.get(name) or "").strip():
            records.append(_record(name, GROUP_DEPLOY, STATUS_INJECTED))
            continue
        derived = _derive_deploy_value(name, repo_key)
        if derived:
            env[name] = derived
            records.append(_record(name, GROUP_DEPLOY, STATUS_DERIVED, REASON_DERIVED))
        else:
            missing.append(name)
            records.append(_record(name, GROUP_DEPLOY, STATUS_MISSING,
                                   REASON_NOT_DERIVABLE))
    if missing:
        env[DEPLOY_MISSING_KEY] = ",".join(missing)
    else:
        env.pop(DEPLOY_MISSING_KEY, None)
    return records


def _model_image(env: dict) -> dict:
    image: dict = {}
    raw = env.get(MODEL_IMAGE_JSON_VAR)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            for key in ("url", "model", "key"):
                if str(parsed.get(key) or "").strip():
                    image[key] = str(parsed[key])
    for key, var in MODEL_IMAGE_COMPONENTS:
        if key in image:
            continue
        value = str(env.get(var) or "").strip()
        if value:
            image[key] = value
    return image


def _declared_model_components(declared_names) -> set:
    declared = {str(name).strip() for name in (declared_names or [])}
    if MODEL_IMAGE_JSON_VAR in declared:
        return {var for _key, var in MODEL_IMAGE_COMPONENTS}
    return {var for _key, var in MODEL_IMAGE_COMPONENTS if var in declared}


def _apply_model(env: dict, declared_names) -> list:
    if not declared_names:
        return []
    image = _model_image(env)
    declared = _declared_model_components(declared_names)
    records: list = []
    missing: list = []
    for key, var in MODEL_IMAGE_COMPONENTS:
        if image.get(key):
            records.append(_record(var, GROUP_MODEL, STATUS_INJECTED,
                                   is_secret=(key == "key")))
        elif var in declared:
            missing.append(var)
            records.append(_record(var, GROUP_MODEL, STATUS_MISSING,
                                   REASON_MODEL_COMPONENT_MISSING,
                                   is_secret=(key == "key")))
    if image:
        existing: dict = {}
        raw = env.get(MODEL_JSON_VAR)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                existing = parsed
        prior = existing.get("image")
        merged = dict(prior) if isinstance(prior, dict) else {}
        merged.update(image)
        existing["image"] = merged
        env[MODEL_JSON_VAR] = json.dumps(existing, ensure_ascii=False)
    if missing:
        env[MODEL_MISSING_KEY] = ",".join(missing)
    else:
        env.pop(MODEL_MISSING_KEY, None)
    return records


def apply_dispatch_env_declarations(env: dict, *, repo_key: str, agent_type: str = "",
                                    custom_fields=None) -> list:
    groups = declared_by_group(custom_fields, agent_type)
    records: list = []
    if deploy_group_active(groups[GROUP_DEPLOY], env):
        records.extend(_apply_deploy(env, repo_key))
    records.extend(_apply_model(env, groups[GROUP_MODEL]))
    return records


def apply_org_env(env: dict, *, org_scoped: bool, org_id: str,
                  issue_number: str) -> list:
    if not org_scoped:
        return []
    records: list = []
    org = str(org_id or "").strip()
    if org:
        env["GRAPE_ORG_ID"] = org
        env["ORG_ID"] = org
        records.append(_record("ORG_ID", GROUP_ORG, STATUS_INJECTED))
        records.append(_record("GRAPE_ORG_ID", GROUP_ORG, STATUS_INJECTED))
        env.pop(ORG_MISSING_KEY, None)
    else:
        records.append(_record("ORG_ID", GROUP_ORG, STATUS_MISSING,
                               REASON_ORG_ID_UNAVAILABLE))
        records.append(_record("GRAPE_ORG_ID", GROUP_ORG, STATUS_MISSING,
                               REASON_ORG_ID_UNAVAILABLE))
        env[ORG_MISSING_KEY] = "1"
    num = str(issue_number or "").lstrip("#").strip()
    if num.isdigit():
        env["ORG_ISSUE_NUMBER"] = num
        records.append(_record("ORG_ISSUE_NUMBER", GROUP_ORG, STATUS_INJECTED))
        env.pop(ORG_ISSUE_MISSING_KEY, None)
    else:
        records.append(_record("ORG_ISSUE_NUMBER", GROUP_ORG, STATUS_MISSING,
                               REASON_ORG_ISSUE_NUMBER_MISSING))
        env[ORG_ISSUE_MISSING_KEY] = "1"
    return records


def runtime_interpreter_record(interpreter: str = "", unavailable: bool = False) -> list:
    if unavailable:
        return [_record("GRAPE_PYTHON", GROUP_RUNTIME, STATUS_UNAVAILABLE,
                        REASON_INTERPRETER_NOT_EXECUTABLE)]
    if interpreter:
        return [_record("GRAPE_PYTHON", GROUP_RUNTIME, STATUS_INJECTED)]
    return []


def validate_task_interpreter(env: dict, *, agent_type: str = "") -> None:
    if str(agent_type or "").strip().lower() != "qa":
        return
    configured = str(env.get("GRAPE_PYTHON") or "").strip()
    if configured and validate_interpreter(configured):
        return
    fallback = ""
    for candidate in (str(shutil.which("python3") or "").strip(), sys.executable):
        if candidate and validate_interpreter(candidate):
            fallback = candidate
            break
    if fallback:
        env["GRAPE_PYTHON"] = fallback
        env.pop(PYTHON_UNAVAILABLE_KEY, None)
        if configured:
            log.warning("task interpreter %s not executable on execution host; "
                        "falling back to %s", configured, fallback)
        return
    env.pop("GRAPE_PYTHON", None)
    env[PYTHON_UNAVAILABLE_KEY] = "1"
    log.warning("task interpreter unavailable on execution host: candidate=%s",
                configured or "-")


def parse_dispatch_env_audit(env) -> dict:
    raw = (env or {}).get(AUDIT_ENV_KEY) if isinstance(env, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return {"items": [], "missing": []}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {"items": [], "missing": []}
    if not isinstance(parsed, dict):
        return {"items": [], "missing": []}
    items = [item for item in (parsed.get("items") or []) if isinstance(item, dict)]
    missing = [str(name) for name in (parsed.get("missing") or []) if str(name).strip()]
    return {"items": items, "missing": missing}


def append_dispatch_env_audit(env: dict, records) -> None:
    if not records:
        return
    merged: dict = {}
    order: list = []
    for item in parse_dispatch_env_audit(env).get("items") or []:
        name = str(item.get("name") or "")
        if name and name not in merged:
            merged[name] = item
            order.append(name)
    for record in records:
        name = str((record or {}).get("name") or "")
        if not name:
            continue
        if name not in merged:
            order.append(name)
        merged[name] = record
    items = [merged[name] for name in order if name in merged]
    missing = [item["name"] for item in items
               if item.get("status") in (STATUS_MISSING, STATUS_UNAVAILABLE)]
    env[AUDIT_ENV_KEY] = json.dumps({"items": items, "missing": missing},
                                    ensure_ascii=False)
