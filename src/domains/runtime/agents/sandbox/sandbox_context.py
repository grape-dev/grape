from __future__ import annotations
from dataclasses import dataclass
import json as _json
import logging

log = logging.getLogger("devops-bot")


@dataclass
class SandboxContext:
    task_id: str = ""
    issue_id: str = ""
    repo_key: str = ""
    user_id: int = 0
    runtime_id: int = 0
    engine_type: str = ""
    sandbox_provider: str = ""
    template_id: str = ""
    provider_id: "int | str" = 0
    platform: str = ""
    skill_name: str = ""
    skill_id: int = 0
    repo_url: str = ""
    bot_token: str = ""
    clone_username: str = ""
    clone_identity_error: str = ""
    work_branch: str = ""


def build_context(task: dict) -> SandboxContext:
    _ri = {}
    _raw_ri = task.get("runtime_info") or "{}"
    if isinstance(_raw_ri, dict):
        _ri = _raw_ri
    elif isinstance(_raw_ri, str):
        try:
            _parsed = _json.loads(_raw_ri)
            if isinstance(_parsed, dict):
                _ri = _parsed
            else:
                log.warning(f"build_context: runtime_info parsed to {type(_parsed).__name__}, expected dict")
        except Exception as e:
            log.warning(f"build_context: runtime_info parse failed: {e}, raw={_raw_ri[:100]}")
    else:
        log.warning(f"build_context: runtime_info unexpected type {type(_raw_ri).__name__}")

    _env_extra = {}
    _raw_env = task.get("env_extra") or "{}"
    if isinstance(_raw_env, str):
        try:
            from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
            _env_extra = decrypt_env_extra(_raw_env, task_id=str(task.get("id") or ""))
        except Exception as _e:
            log.warning(f"build_context: env_extra decrypt failed: {_e}")
    elif isinstance(_raw_env, dict):
        _env_extra = _raw_env

    repo_full_name = (_env_extra.get("REPO_KEY") or task.get("repo_key")
                      or _env_extra.get("REPO_FULL_NAME") or "")
    try:
        from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _bot_from_env

        bot_token = (_bot_from_env(_env_extra, repo_full_name)
                     or task.get("repo_gitcode_token") or "")
    except Exception:
        # 兜底同样按平台卡派生（此前写死 BOT_GITCODE_TOKEN：gitee/gitlab 恒空）
        try:
            from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _bfe
            bot_token = _bfe(_env_extra, repo_full_name) or task.get("repo_gitcode_token") or ""
        except Exception:
            bot_token = task.get("repo_gitcode_token") or ""
    work_branch = _env_extra.get("GRAPE_WORK_BRANCH", "")
    # clone 地址单点派生（平台卡 host）。过去这里写死 gitcode.com，gitee/github/gitlab
    # 仓会被当成 gitcode 仓去 clone；派生失败留空，由调用方按"无仓库"处理。
    repo_url = ""
    clone_username = ""
    clone_identity_error = ""
    if repo_full_name:
        try:
            from src.domains.runtime.vcs.clone_endpoint import clone_url as _clone_url

            repo_url = _clone_url(repo_full_name)
        except Exception as e:
            log.warning(f"build_context: clone endpoint resolve failed ({repo_full_name}): {e}")
        # 用户名：basic_password 平台（gitee）必须是令牌所属账号 login（Issue #6100）。
        # 派生失败显式标记不可克隆，由调用方（cloud_worker）在建箱前失败，
        # 不再回退卡 bot_username / owner。
        try:
            from src.domains.runtime.vcs.clone_endpoint import (
                CloneEndpointError as _CloneEndpointError,
            )
            from src.domains.runtime.vcs.clone_identity import username_for_token as _user_for_token

            clone_username, _cu_src = _user_for_token(
                (repo_full_name.split(":", 1)[0] if ":" in repo_full_name else "gitcode"),
                bot_token, repo_full_name)
            log.debug(f"build_context: clone username source={_cu_src}")
        except _CloneEndpointError as e:
            clone_identity_error = str(e)
            log.error(f"build_context: clone username unresolved ({repo_full_name}): "
                      f"code={getattr(e, 'code', '') or '-'} err={e}")
        except Exception as e:
            clone_identity_error = str(e)
            log.warning(f"build_context: clone username resolve failed ({repo_full_name}): {e}")

    from src.domains.runtime.public import runtime_info_platform
    return SandboxContext(
        task_id=task.get("id") or "",
        issue_id=task.get("issue_id") or "",
        repo_key=task.get("repo_key") or "",
        user_id=task.get("user_id") or 0,
        runtime_id=task.get("runtime_id") or 0,
        # engine_type：引擎类型(hermes/opencode)，从 runtime_info 读取。
        # 不 fallback 到业务角色(vod/issue/coding)——那是 agent_tasks.agent_type，不是引擎类型。
        # 为空时: LLM 凭据查询落通用兜底('common')；引擎安装走 backend_for_engine() 推断。
        engine_type=_ri.get("engine_type") or "",
        sandbox_provider=task.get("sandbox_provider") or "",
        template_id=_ri.get("template_id") or "",
        provider_id=_ri.get("provider_id") or 0,
        platform=runtime_info_platform(_ri),
        skill_name=task.get("skill") or "",
        skill_id=task.get("skill_id") or 0,
        repo_url=repo_url,
        bot_token=bot_token,
        clone_username=clone_username,
        clone_identity_error=clone_identity_error,
        work_branch=work_branch,
    )
