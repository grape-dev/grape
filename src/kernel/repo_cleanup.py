"""仓库级联清理（Issue #340）。

解除托管（平台侧手动解除 / 代码仓侧删除仓库）时，以 repo_key 为索引，
事务化清空该仓库在平台内的全部关联数据：

- 需求中心：issue / issue_state / issue_agent_session
- 事件流水线：events / event_skipped / event_thread / event_route_config
  / agent_tasks / task_messages
- 会话：chat_conversations / chat_messages / chat_agent_session
  / devops_agent_session / vod_conversations
- 知识：agent_shared_knowledge / scene_knowledge_ref + workspace 知识基线文件
- 场景关联：devops_pipeline_scene
- 技能：skill(repo scope) + skills/repo/{repo_key} 目录
- IM 绑定：repo_im_group_binding
- onboarding 幂等标记：meta

设计（docs/issue-340/plan.md）：
- DB 清理封装为单事务，失败 rollback + 抛 RepoCleanupError（可重试，无半清理）；
- 文件系统清理在 DB 提交后执行，meta 表 pending 标记 + retry_pending_file_cleanups 补偿；
- 全部清理动作写 audit_logs 审计日志（哈希链）。
"""
from __future__ import annotations

import os
import re
import shutil

from src.kernel.config import log
# 能力端口：kernel 不 import src.domains；域实现在装配层 src/api/contracts_wiring.py 绑定。
# 只在调用点解析（_accounts.x / _pipeline.x / _repos.x），不在模块级取符号。
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import pipeline as _pipeline
from src.kernel.ports import repos as _repos


class RepoCleanupError(Exception):
    """级联清理失败（DB 事务已回滚，可安全重试）。"""


# 以 repo_key 直删的表（依赖序：先删被引用方的子表，见 _DB_DELETE_STEPS）
_REPO_KEY_TABLES = (
    "issue",
    "issue_state",
    "issue_agent_session",
    "events",
    "event_skipped",
    "event_thread",
    "event_route_config",
    "agent_tasks",
    "agent_shared_knowledge",
    "devops_pipeline_scene",
    "chat_conversations",
    "chat_agent_session",
    "devops_agent_session",
    "repo_im_group_binding",
    "pipeline_instances",
    # Issue #5472：仓库级 bot/webhook 凭据行（实际删除经 insight public 原语，
    # 见下方 _repos.purge_repo_credentials；此处登记保证清单/审计口径完整）。
    "grape_t_repo_credentials",
)


def _normalize_keys(repo_key: str) -> list[str]:
    """repo_key 带/不带 provider 前缀双写兼容（FR-21.5: 通用化，支持 gitcode/github）。"""
    if not repo_key:
        return []
    from src.kernel.repo_key import parse_repo_key
    provider, owner, repo = parse_repo_key(repo_key)
    base = f"{owner}/{repo}" if owner and repo else repo_key
    keys = [repo_key, f"{provider}:{base}", base]
    return list(dict.fromkeys(k for k in keys if k))


def _existing_tables(c) -> set[str]:
    """探测当前库中实际存在的表（老库可能缺新表，跳过不中断事务）。"""
    try:
        rows = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r[0] for r in rows}
    except Exception:
        # MySQL 兼容层
        try:
            rows = c.execute("SHOW TABLES").fetchall()
            return {list(r)[-1] for r in rows}
        except Exception:
            return set()


def cascade_cleanup_repo_data(repo_key: str, owner: str, repo: str,
                              trigger: str = "platform",
                              operator_id: int = 0,
                              dry_run: bool = False) -> dict:
    """级联清空仓库全部关联数据（Issue #340）。

    Args:
        repo_key: owner/repo（可带 provider 前缀，内部双写兼容）
        owner/repo: 用于文件系统路径（含路径安全校验）
        trigger: platform | webhook | polling | legacy（写入审计日志）
        operator_id: 触发用户 ID（审计用）
        dry_run: 仅统计不删除

    Returns:
        {"tables": 删除行数, "skill_dirs": 0, "workspace_dirs": 0,
         "dry_run": bool, "trigger": str}

    Raises:
        RepoCleanupError: DB 事务失败（已回滚，可重试）
    """
    keys = _normalize_keys(repo_key)
    stats = {"tables": 0, "skill_dirs": 0, "workspace_dirs": 0,
             "dry_run": bool(dry_run), "trigger": trigger}
    if not keys:
        return stats

    # 路径安全校验：owner/repo 仅允许字母数字、点、下划线、连字符（防路径穿越）
    if owner and repo and not (re.match(r'^[\w.\-]+$', owner) and re.match(r'^[\w.\-]+$', repo)):
        log.warning(f"Cleanup skipped: invalid owner/repo {owner}/{repo}")
        return stats

    # 跨库事务不可得：按域拆成两段级联（各自本域一个事务）；dry-run 只统计直删表，
    # 与原实现口径一致。两段都在「子表先删 → 直删 → 技能/幂等键」顺序内完成。
    try:
        _rt_stats = _pipeline.purge_repo_rows(keys, dry_run=bool(dry_run))
    except Exception as e:
        log.warning(f"Cascade cleanup runtime segment failed (rolled back) {repo_key}: {e}")
        _audit(repo_key, trigger, operator_id, {"error": str(e), "rolled_back": True, "segment": "runtime"})
        raise RepoCleanupError(f"cascade cleanup failed: {e}") from e
    try:
        _mg_stats = _repos.purge_repo_rows(keys, dry_run=bool(dry_run))
    except Exception as e:
        log.warning(f"Cascade cleanup mgmt segment failed after runtime committed {repo_key}: {e}")
        _audit(repo_key, trigger, operator_id,
               {"error": str(e), "runtime_committed": True, "segment": "mgmt"})
        raise RepoCleanupError(f"cascade cleanup failed at mgmt segment: {e}") from e
    # Issue #5472：仓库级凭据（bot/webhook）必须随解除托管清空，否则再次托管会
    # 复用已失效令牌并跳过邀请 → 必然 403。凭据表归 insight，经 mgmt public 原语
    # 删除（跨库拓扑可生效），与本段统计合并。
    try:
        _cred_stats = _repos.purge_repo_credentials(keys, dry_run=bool(dry_run))
    except Exception as e:
        log.warning(f"Cascade cleanup credential segment failed {repo_key}: {e}")
        _audit(repo_key, trigger, operator_id,
               {"error": str(e), "segment": "credentials"})
        raise RepoCleanupError(f"cascade cleanup failed at credential segment: {e}") from e
    _rt_stats = dict(_rt_stats)
    _mg_stats = {**_mg_stats, **_cred_stats}
    stats["tables"] = sum(_rt_stats.values()) + sum(_mg_stats.values())
    stats["by_table"] = {**_rt_stats, **_mg_stats}

    # ---- 文件系统清理（DB 提交后，补偿机制）----
    if not dry_run:
        _cleanup_files(keys, owner, repo, stats)

    log.info(f"Cascade cleanup {repo_key} (trigger={trigger}): {stats}")
    _audit(repo_key, trigger, operator_id, stats)
    return stats


def _audit(repo_key: str, trigger: str, operator_id: int, detail: dict) -> None:
    try:
        _accounts.log_audit(
            "repo_cascade_cleanup",
            user_id=operator_id,
            detail={"repo_key": repo_key, "trigger": trigger, **detail},
        )
    except Exception as e:
        log.warning(f"Cascade cleanup audit failed: {e}")


def _cleanup_files(keys: list[str], owner: str, repo: str, stats: dict) -> None:
    """skill 目录 + workspace 知识基线目录清理（带 meta pending 补偿标记）。"""
    from src.kernel.session_manager import db, db_lock

    def _mark_pending(k: str, on: bool):
        try:
            _key = f"cleanup_pending:{k}"
            if on:
                _pipeline.meta_set(_key, "1")
            else:
                _pipeline.meta_delete_keys([_key])
        except Exception as e:
            log.warning(f"Cleanup pending mark failed ({k}): {e}")

    # 1. 仓库 skill 目录（skills/repo/{repo_key}/）
    try:
        _repo_skills_base = os.path.join(os.path.dirname(_repos.SKILL_DIR), "repo")
        for k in keys:
            _dir = os.path.join(_repo_skills_base, k)
            if os.path.isdir(_dir):
                _mark_pending(k, True)
                try:
                    shutil.rmtree(_dir)
                    stats["skill_dirs"] += 1
                    _mark_pending(k, False)
                except Exception as e:
                    log.warning(f"Cleanup skill dir failed ({k}): {e}")
    except Exception as e:
        log.warning(f"Cleanup skill dir failed: {e}")

    if not (owner and repo):
        return

    # 2. workspace 知识基线目录（data/workspaces/...，新旧路径兼容）
    try:
        from src.kernel.config import WORKSPACE_DIR
        from src.kernel.repo_key import parse_repo_key, workspace_repo_dir
        _ws_base = WORKSPACE_DIR
        _provider, _, _ = parse_repo_key(keys[0]) if keys else ("gitcode", "", "")
        _provider = _provider or "gitcode"
        candidates = [
            workspace_repo_dir(keys[0]) if keys else "",
            os.path.join(_ws_base, owner, repo),
            os.path.join(_ws_base, repo),
            os.path.join(_ws_base, "feishu", f"{owner}_{repo}"),
            os.path.join(_ws_base, "vod", f"{owner}_{repo}"),
            os.path.join(_ws_base, "vod", _provider, f"{owner}_{repo}"),
            os.path.join(_ws_base, "history", owner, repo),
            os.path.join(_ws_base, "history", f"gitcode:{owner}", repo),
            os.path.join(_ws_base, "history", owner, _provider, f"{owner}_{repo}"),
        ]
        _pending_key = keys[0]
        _pending_on = False
        for _dir in candidates:
            _abs = os.path.normpath(_dir)
            if os.path.isdir(_abs) and _abs.startswith(os.path.normpath(_ws_base) + os.sep):
                if not _pending_on:
                    _mark_pending(_pending_key, True)
                    _pending_on = True
                try:
                    shutil.rmtree(_abs)
                    stats["workspace_dirs"] += 1
                except Exception as e:
                    log.warning(f"Cleanup workspace dir failed ({_abs}): {e}")
        if _pending_on:
            # 候选路径全部删除完成 → 清除 pending 标记；
            # 仍有目录残留（删除失败）→ 保留 pending 标记供 retry_pending_file_cleanups 重试。
            _still = any(os.path.isdir(os.path.normpath(d)) for d in candidates
                         if os.path.normpath(d).startswith(os.path.normpath(_ws_base) + os.sep))
            _mark_pending(_pending_key, bool(_still))
    except Exception as e:
        log.warning(f"Cleanup workspace dir failed: {e}")


def retry_pending_file_cleanups() -> int:
    """重试历史失败的文件清理（meta 表 cleanup_pending:* 标记）。

    Returns:
        仍存在的 pending 标记数（0 = 全部清理完成）
    """
    pending = []
    try:
        pending = _pipeline.meta_keys_like("cleanup_pending:")
    except Exception as e:
        log.warning(f"Retry pending cleanups: read meta failed: {e}")
        return -1

    from src.kernel.config import WORKSPACE_DIR
    from src.kernel.repo_key import parse_repo_key, split_owner_repo, workspace_repo_dir
    _repo_skills_base = os.path.join(os.path.dirname(_repos.SKILL_DIR), "repo")

    remaining = 0
    for key in pending:
        rk = key[len("cleanup_pending:"):]
        provider, owner, repo_name = parse_repo_key(rk)
        if not (owner and repo_name):
            owner, repo_name = split_owner_repo(rk)
        done = True
        # skill 目录
        _dir = os.path.join(_repo_skills_base, rk)
        if os.path.isdir(_dir):
            try:
                shutil.rmtree(_dir)
            except Exception:
                done = False
        # workspace 目录
        if owner and repo_name:
            for cand in (workspace_repo_dir(rk),
                         os.path.join(WORKSPACE_DIR, owner, repo_name),
                         os.path.join(WORKSPACE_DIR, repo_name)):
                _abs = os.path.normpath(cand)
                if os.path.isdir(_abs) and _abs.startswith(os.path.normpath(WORKSPACE_DIR) + os.sep):
                    try:
                        shutil.rmtree(_abs)
                    except Exception:
                        done = False
        if done:
            try:
                _pipeline.meta_delete_keys([key])
            except Exception:
                pass
        else:
            remaining += 1
    return remaining
