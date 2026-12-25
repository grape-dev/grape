"""MgmtService LocalProvider — 同实例跨 schema SQL 实现（Issue #699 Phase 5）.

设计依据：docs/weekly-09/grape-unified-implementation-design.md §7.3.

同实例模式：直接查 grape_mgmt schema（SQLite 用 mgmt_ 前缀）。
表名通过 t_mgmt() 映射，在 GRAPE_SCHEMA_MODE 未启用时返回裸表名（存量零回归）。
"""
from __future__ import annotations

import json
from typing import Any

from src.kernel import db_registry, session_manager
from src.kernel.db import t_mgmt
from src.kernel.security_keyring_store import (
    META_KEY as _KEYRING_META_KEY,
    TABLE_DDL as _KEYRING_TABLE_DDL,
    TABLE_NAME as _KEYRING_TABLE_NAME,
    verify_table as _verify_keyring_table_on_conn,
)

_DOMAIN = "mgmt"


def _t(name: str) -> str:
    """表名：自有 DSN → 裸名；共享进程库 → 跨 schema 前缀（与 RuntimeServiceLocal 同口径）。"""
    return name if db_registry.uses_own_dsn(_DOMAIN) else t_mgmt(name)
from src.kernel import db_registry, session_manager
from src.kernel.config import log
from src.domains.contracts.mgmt_service import MgmtService


def _provider_of_repo_key(repo_key: str) -> str:
    """repo_key → provider（权威解析走 parse_repo_key，不枚举平台字面量）。"""
    try:
        from src.kernel.repo_key import parse_repo_key
        return parse_repo_key(repo_key or "")[0] or ""
    except Exception as e:  # 解析失败不阻断合同读，落空后按无卡派生
        log.warning(f"mgmt_local: parse_repo_key({repo_key!r}) failed: {e}")
        return ""


def _provider_credential_columns(provider: str) -> tuple[str, str]:
    """provider → (bot token 列名, webhook token 列名)。

    D105-17/D106 口径：平台卡 token_storage_field / webhook_token_field 优先；
    卡缺省（字段为空或无卡）按 bot_<p>_token / <p>_webhook_token 派生——与
    platform_card builder 的缺省派生逐字节一致（存量 gitcode/github 列名不变）。
    派生列名只用于「该列存在时回落读」，物理列缺失（gitee/gitlab 终态：凭据
    只落 grape_t_repo_credentials）由调用方忽略，不报错。
    """
    tok_col = wh_col = ""
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider) if provider else None
        if card is not None:
            tok_col = card.token_storage_field or ""
            wh_col = card.webhook_token_field or ""
    except Exception as e:
        log.warning(f"mgmt_local: platform card lookup failed for {provider!r}: {e}")
    if not tok_col and provider:
        tok_col = f"bot_{provider}_token"
    if not wh_col and provider:
        wh_col = f"{provider}_webhook_token"
    return tok_col, wh_col


def _repo_credential(repo_key: str, cred_type: str) -> str:
    """读 grape_t_repo_credentials 单仓库凭据（S82/D58 起为凭据唯一权威）。

    cred_type ∈ {'bot','webhook'}（平台语义由 repo_key 前缀承载，D99）；
    表不存在（旧库/裁剪库）或读失败 → 空串（调用方回落历史列），并留 warning。

    表归 insight（table_ownership.json），读写只经 insight public 的
    `repo_credential_value`（任意拓扑原语：自有 DSN 走 insight 连接，单库回落进程库），
    本模块不再持有该表的 SQL——原先在 mgmt 连接上直读，独立三库拓扑下必然 1146。
    """
    try:
        from src.domains.insight import public as _insight_public
        raw = _insight_public.repo_credential_value(repo_key, cred_type)
    except Exception as e:
        log.warning(f"mgmt_local: grape_t_repo_credentials read failed ({repo_key}, {cred_type}): {e}")
        return ""
    if not raw:
        return ""
    from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
    return decrypt_field_or_empty(raw, field=cred_type, repo_key=repo_key)


def _as_int(value, default: int = 0) -> int:
    """宽松整数归一：None/空串/非数字脏值 → default（绝不抛）。

    Issue #3906 复审 Optional：`managed_repos.webhook_id` 是只读诊断列，历史存在
    字符串写入（docs/weekly-08/issue372-user-token-core-requirements.md FR-23），
    而本函数被 webhook 鉴权读路径调用——int() 直抛会被上层捕获成空配置，让该仓
    投递全部退化成 unmanaged 404，等于丢事件。
    """
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


#: 双读分歧日志限频（CS4-02）：同一仓 1h 内最多一条，进程内即够（诊断信号）
_DUAL_READ_LOG_AT: dict[str, float] = {}
_DUAL_READ_LOG_INTERVAL_SEC = 3600
_DUAL_READ_LOG_MAX = 2048


def _dual_read_log_due(repo_key: str) -> bool:
    """该仓本窗口内是否还没打过双读分歧日志（并顺手淘汰过期项/限长）。"""
    import time as _time

    now = _time.time()
    last = _DUAL_READ_LOG_AT.get(repo_key, 0.0)
    if now - last < _DUAL_READ_LOG_INTERVAL_SEC:
        return False
    _DUAL_READ_LOG_AT[repo_key] = now
    if len(_DUAL_READ_LOG_AT) > _DUAL_READ_LOG_MAX:
        _cut = now - _DUAL_READ_LOG_INTERVAL_SEC
        for k in [k for k, v in list(_DUAL_READ_LOG_AT.items()) if v < _cut]:
            _DUAL_READ_LOG_AT.pop(k, None)
        if len(_DUAL_READ_LOG_AT) > _DUAL_READ_LOG_MAX:
            # CS4-22：按时间淘汰最旧项，保留其余仓的 1h 抑制状态。整表 clear()
            # 会让投递风暴期所有仓的限频同时失效（下一轮各仓各刷一条）。
            _overflow = len(_DUAL_READ_LOG_AT) - _DUAL_READ_LOG_MAX
            for _k, _ in sorted(_DUAL_READ_LOG_AT.items(), key=lambda kv: kv[1])[:_overflow]:
                _DUAL_READ_LOG_AT.pop(_k, None)
    return True


class MgmtServiceLocal(MgmtService):
    """同实例模式：直接查 grape_mgmt schema（SQLite 用 mgmt_ 前缀）。"""

    @property
    def _own_dsn(self) -> bool:
        return db_registry.uses_own_dsn(_DOMAIN)

    def authz_check(self, payload: dict) -> dict:
        from src.domains.authz import facade
        return facade.check(payload)

    def vcs_role_parse_member_event(self, provider: str, repo_key: str,
                                    event_header: str, payload: dict) -> dict | None:
        from src.domains.authz import vcs_role_sync
        return vcs_role_sync.parse_member_event(provider, repo_key, event_header, payload)

    def vcs_role_handle_member_event(self, provider: str, repo_key: str,
                                     event_header: str, payload: dict) -> dict:
        from src.domains.authz import vcs_role_sync
        return vcs_role_sync.handle_member_event(provider, repo_key, event_header, payload)

    def vcs_role_repo_scope_for(self, repo_key: str) -> str:
        from src.domains.authz import vcs_role_sync
        return vcs_role_sync.repo_scope_for(repo_key)

    def vcs_role_migrate_repo(self, old_repo_key: str, new_repo_key: str, *,
                              old_scope: str = "", new_scope: str = "") -> dict:
        from src.domains.authz import vcs_role_sync
        return vcs_role_sync.migrate_repo_authz(
            old_repo_key, new_repo_key, old_scope=old_scope, new_scope=new_scope)

    def vcs_role_enqueue_repo_users(self, repo_key: str, *, trigger: str = "",
                                    extra_users=None) -> int:
        from src.domains.authz import vcs_role_sync
        return vcs_role_sync.enqueue_repo_users(
            repo_key, trigger=trigger, extra_users=extra_users)

    @property
    def _db(self):
        return db_registry.domain_db(_DOMAIN) or session_manager.db

    @property
    def _lock(self):
        return db_registry.domain_lock(_DOMAIN) if self._own_dsn else session_manager.db_lock

    def _managed_repo_row(self, c, repo_key: str) -> dict:
        """整行读出为 dict（SELECT *：列名随卡/库版本而变——旧库缺派生列时
        调用方按 .get() 落空，不做动态列名 SQL 拼接）。"""
        c.execute(
            f"SELECT * FROM {_t('managed_repos')} WHERE repo_key=?",
            (repo_key,),
        )
        row = c.fetchone()
        if not row:
            return {}
        cols = [d[0] for d in c.description] if c.description else []
        return dict(zip(cols, row)) if cols else dict(row)

    def get_repo_webhook_config(self, repo_key: str) -> dict:
        """B 校验 webhook 时调用——返回 repo_key, webhook_token, bot_username, org_id。

        凭据按 repo_key 前缀 provider 派生（卡列 → rc 单表优先），不再恒取
        gitcode_webhook_token（gitee/github/gitlab 仓此前恒空）。

        Issue #5374（A 档 / D 档）：验签密钥优先级改为
        ``managed_repos.webhook_secret`` → ``grape_t_repo_credentials`` → 平台 webhook 列。
        旧顺序把 rc（用户 OAuth token，会随刷新/重新授权漂移）放在最前，随机密钥被
        完全遮蔽 → GitHub 仓反复托管后所有真实投递 403；平台列是平台自写的长期值，
        也优先于会变动的 rc。同时返回 ``webhook_secret_source``（D 档可观测）：验签
        失败日志据此直接给出「密钥来自哪一层」，排查不再靠猜。
        """
        provider = _provider_of_repo_key(repo_key)
        _, wh_col = _provider_credential_columns(provider)
        with self._lock:
            c = self._db.cursor()
            data = self._managed_repo_row(c, repo_key)
            if not data:
                return {}
            platform_col = str((data.get(wh_col) if wh_col else "") or "")
            if platform_col:
                # 复审 R2（CS5-16）：该列写侧是 `_encrypt_repo_secret`（N3 密文），而本单把
                # 平台列提到 rc 之前——密文一旦被当作 HMAC 密钥，验签恒失败、投递全量 403
                # （旧顺序 rc 在前且已解密，故此前不暴露）。解密口径与
                # `db.get_platform_webhook_token` 一致：历史明文无分隔符原样返回。
                # 解不开（密钥环变更）时置空、回落 rc，不让密文进入验签。
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                platform_col = str(decrypt_field_or_empty(
                    platform_col, field="platform_webhook", repo_key=repo_key) or "")
            # Issue #5374 C1：secret 列落库为信封密文（存量明文无冒号原样返回），
            # 验签前必须解密；解不开按未配置 → 回落平台列 / rc，绝不拿密文验签。
            webhook_secret = str(data.get("webhook_secret") or "")
            if webhook_secret:
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                webhook_secret = str(decrypt_field_or_empty(
                    webhook_secret, field="webhook_secret", repo_key=repo_key) or "")
            _rc_token = ""
            try:
                _rc_token = str(_repo_credential(repo_key, "webhook") or "")
            except Exception as _e:  # noqa: BLE001 - rc 读失败按「无 rc」处理，回落平台列
                log.warning(f"webhook rc read failed ({repo_key}): {type(_e).__name__}")
            if webhook_secret:
                webhook_token = webhook_secret
                webhook_secret_source = "webhook_secret"
                # Issue #5374：切读后「双读校验」——旧优先级（rc → 平台列 → secret）
                # 会取到哪一路？不一致即说明该仓尚未对齐（上游 hook 可能仍是旧密钥）。
                # 只记来源与存在性，不记值；对账任务据拒绝台账收敛。
                try:
                    _rc_legacy = _rc_token
                    _legacy = _rc_legacy or platform_col or webhook_secret
                    if _legacy and _legacy != webhook_token:
                        _legacy_src = ("repo_credential" if _rc_legacy
                                       else ("platform_column" if platform_col
                                             else "webhook_secret"))
                        # CS4-02：验签读路径每投递一次，分歧日志按仓 1h 限频，避免投递
                        # 风暴期把真正信号淹掉（GC-4：只删日志，不改判定）
                        if _dual_read_log_due(repo_key):
                            log.warning(
                                f"webhook dual-read divergence: repo={repo_key} "
                                f"chosen=webhook_secret legacy_source={_legacy_src}")
                except Exception as _e:  # noqa: BLE001 - 诊断日志不影响验签
                    log.warning(f"webhook dual-read log skipped ({repo_key}): {_e}")
            elif _rc_token:
                # F0（架构守护，Critical）：**rc 必须排在平台列之前**。
                # S82 之后凭据单写 rc、平台 token 列已冻结；全局换发只重建 hook + 写 rc，
                # 不写平台列 → 若平台列优先，换发后的路径 A 仓会拿「旧 token」验签，
                # 该 provider 下投递全量 403 且库里看不出异常。平台列只作末位存量兼容。
                webhook_token = _rc_token
                webhook_secret_source = "repo_credential"
            elif platform_col:
                webhook_token = platform_col
                webhook_secret_source = "platform_column"
            else:
                webhook_token = ""
                webhook_secret_source = "none"
        return {
            "repo_key": data.get("repo_key", repo_key),
            "webhook_token": webhook_token,
            "webhook_secret_source": webhook_secret_source,
            "bot_username": data.get("bot_username") or "",
            "org_id": data.get("org_id") or 0,
            # Issue #3906：平台记录的 hook id。拒绝日志据此区分「哪条 hook 是平台建的、
            # 哪条是 GitCode 后台残留的陈旧副本」——只读诊断字段，不参与验签。
            # 非数字脏值落 0（该列历史有字符串写入，见 docs/weekly-08/issue372 FR-23）：
            # 这里是 webhook 鉴权读路径，抛异常会让 `_webhook_config` 归空 → 该仓投递
            # 全变 unmanaged 404（事件全丢），绝不能因一个诊断字段炸掉验签。
            "webhook_id": _as_int(data.get("webhook_id")),
        }

    def get_agent_session(self, repo_key: str, agent_type: str) -> dict:
        """B 路由判定时调用——返回 runtime_id, skill, skill_id。

        devops_agent_session 无 runtime_id/skill_id 列，skill 从 skill 字段取，
        runtime_id 由 agent_type_runtime_pool 查询补全（0=未绑定）。
        """
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT id, repo_key, agent_type, skill, status "
                f"FROM {_t('devops_agent_session')} "
                f"WHERE repo_key=? AND agent_type=?",
                (repo_key, agent_type),
            )
            row = c.fetchone()
            if not row:
                return {}
            cols = [d[0] for d in c.description] if c.description else []
            data = dict(zip(cols, row)) if cols else dict(row)
            # 补全 runtime_id：从 agent_type_runtime_pool 查询绑定的引擎
            try:
                c.execute(
                    f"SELECT runtime_id FROM {_t('agent_type_runtime_pool')} "
                    f"WHERE agent_type=? AND enabled=1 "
                    f"ORDER BY priority ASC, weight DESC LIMIT 1",
                    (agent_type,),
                )
                pool_row = c.fetchone()
                data["runtime_id"] = pool_row[0] if pool_row else 0
            except Exception:
                data["runtime_id"] = 0
            data["skill_id"] = data.get("skill", "")
            return data

    def get_scene_config(self, repo_key: str) -> list:
        """B 读取场景节点——返回 scene_id, nodes_json, name, display_name 列表。"""
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT scene_id, nodes_json, name "
                f"FROM {_t('devops_pipeline_scene')} WHERE repo_key=? "
                f"AND is_active=1",
                (repo_key,),
            )
            rows = c.fetchall()
            if not rows:
                return []
            cols = [d[0] for d in c.description] if c.description else []
            return [dict(zip(cols, r)) for r in rows] if cols else [dict(r) for r in rows]

    def get_scene_pool_engine_ids(self, scene_id: str) -> list:
        """C 引擎选择时调用——返回场景绑定的引擎 ID 列表。

        场景→引擎绑定通过 agent_type_runtime_pool 间接关联（按 agent_type 查池）。
        """
        with self._lock:
            c = self._db.cursor()
            # 读场景 nodes_json 获取 agent_type 列表
            c.execute(
                f"SELECT nodes_json FROM {_t('devops_pipeline_scene')} "
                f"WHERE scene_id=?",
                (scene_id,),
            )
            row = c.fetchone()
            if not row:
                return []
            try:
                nodes = json.loads(row[0]) if row[0] else []
            except (json.JSONDecodeError, TypeError):
                return []
            # 提取 nodes 中的 agent_type
            agent_types = set()
            for node in nodes:
                tag = (node.get("tag") or node.get("skill") or "").lower()
                if tag:
                    agent_types.add(tag)
            if not agent_types:
                return []
            # 查池绑定
            placeholders = ",".join("?" * len(agent_types))
            c.execute(
                f"SELECT DISTINCT runtime_id FROM {_t('agent_type_runtime_pool')} "
                f"WHERE agent_type IN ({placeholders}) AND enabled=1",
                list(agent_types),
            )
            return [r[0] for r in c.fetchall()]

    def verify_session_token(self, token_hash: str) -> dict:
        """C Worker 鉴权时调用——返回 credential_id, scope, owner_id。"""
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT id, session_key, repo_key, agent_type, user_id, expires_at "
                f"FROM {_t('session_api_tokens')} "
                f"WHERE token_sha256=?",
                (token_hash,),
            )
            row = c.fetchone()
            if not row:
                return {}
            cols = [d[0] for d in c.description] if c.description else []
            data = dict(zip(cols, row)) if cols else dict(row)
            data["credential_id"] = data.get("id")
            data["scope"] = "session"
            data["owner_id"] = data.get("user_id", 0)
            return data

    def get_bot_config(self, repo_key: str) -> dict:
        """B/C 读取 Bot 配置——bot_token, bot_username, webhook_token。

        凭据按 repo_key 前缀 provider 派生（平台卡列名 → rc 单表优先）；不再
        恒取 bot_gitcode_token / gitcode_webhook_token（gitee/github/gitlab 仓
        经合同给下游的 bot/webhook token 此前恒空）。
        """
        provider = _provider_of_repo_key(repo_key)
        bot_col, wh_col = _provider_credential_columns(provider)
        with self._lock:
            c = self._db.cursor()
            data = self._managed_repo_row(c, repo_key)
            if not data:
                return {}
            def _platform_decrypt(val) -> str:
                raw = str(val or "")
                if not raw:
                    return ""
                from src.domains.mgmt.auth.credential_crypto import decrypt_field_or_empty
                return str(decrypt_field_or_empty(raw, field="platform_bot", repo_key=repo_key) or "")

            bot_token = (
                _repo_credential(repo_key, "bot")
                or _platform_decrypt(data.get(bot_col) if bot_col else "")
                or ""
            )
            webhook_token = (
                _repo_credential(repo_key, "webhook")
                or _platform_decrypt(data.get(wh_col) if wh_col else "")
                or ""
            )
        return {
            "bot_token": bot_token,
            "bot_username": data.get("bot_username") or "",
            "webhook_token": webhook_token,
        }

    def get_skill(self, skill_id: str) -> Any:
        """技能加载——返回技能定义。"""
        with self._lock:
            c = self._db.cursor()
            try:
                skill_id_int = int(skill_id)
            except (ValueError, TypeError):
                skill_id_int = 0
            if not skill_id_int:
                # 按名称查
                c.execute(
                    f"SELECT * FROM {_t('skill')} WHERE skill_name=? LIMIT 1",
                    (skill_id,),
                )
            else:
                c.execute(
                    f"SELECT * FROM {_t('skill')} WHERE id=? LIMIT 1",
                    (skill_id_int,),
                )
            row = c.fetchone()
            if not row:
                return None
            cols = [d[0] for d in c.description] if c.description else []
            return dict(zip(cols, row)) if cols else dict(row)


    # ---- P2 服务接口补齐（N6/N8/N9/N10，mgmt 只读白名单） ----

    _REPO_PUBLIC_COLS = ("repo_key", "repo_owner", "repo_name", "full_name", "webhook_id",
                         "dev_scene", "host_status", "bot_username", "org_id", "deploy_url",
                         "bot_token_status", "host_vcs_username", "created_at", "is_admin")
    _REPO_SECRET_COLS = ("gitcode_webhook_token", "webhook_secret", "bot_gitcode_token",
                         "bot_github_token", "github_webhook_token")
    _MAPPING_COLUMNS = {"feishu": "feishu_open_id", "gitcode": "gitcode_user",
                        "github": "github_login", "dingtalk": "dingtalk_user_id"}

    def get_repo_bundle(self, repo_key: str) -> dict:
        """N6：仓库配置 + 凭据「有/无」 + webhook 配置 + 场景（不含 token 明文）。"""
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT {', '.join(self._REPO_PUBLIC_COLS)} FROM {_t('managed_repos')} "
                f"WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            if not row:
                return {}
            out = dict(zip(self._REPO_PUBLIC_COLS, row))
            c.execute(
                f"SELECT {', '.join(self._REPO_SECRET_COLS)} FROM {_t('managed_repos')} "
                f"WHERE repo_key=?", (repo_key,))
            flags = c.fetchone() or ()
            out["credentials"] = {
                name.replace("_token", ""): bool(flags[i]) for i, name in enumerate(self._REPO_SECRET_COLS)
            } if flags else {}
            c.execute(
                f"SELECT scene_id, name, is_active FROM {_t('devops_pipeline_scene')} "
                f"WHERE repo_key=? AND is_active=1 ORDER BY name", (repo_key,))
            out["scenes"] = [{"scene_id": r[0], "name": r[1] or r[0], "is_active": r[2]}
                             for r in c.fetchall()]
            return out

    def get_account(self, account_id: str) -> dict:
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT id, username, nickname, status FROM {_t('grape_accounts')} WHERE id=?",
                (account_id,))
            row = c.fetchone()
            if not row:
                return {}
            out = {"id": row[0], "username": row[1], "display_name": row[2] or row[1],
                   "status": row[3], "org_id": None}
            try:
                c.execute(f"SELECT org_id FROM {_t('org_member')} WHERE user_id=? "
                          f"ORDER BY org_id LIMIT 1", (account_id,))
                org = c.fetchone()
                out["org_id"] = org[0] if org else None
            except Exception:  # noqa: BLE001 - 旧库无 org_member 时不影响主字段
                out["org_id"] = None
            return out

    def get_knowledge(self, knowledge_id: int) -> dict:
        cols = ("id", "name", "description", "scope", "repo_key", "agent_type", "issue_num",
                "status", "updated_at", "content_hash", "obs_key", "file_path")
        with self._lock:
            c = self._db.cursor()
            c.execute(
                f"SELECT {', '.join(cols)} FROM {_t('agent_shared_knowledge')} WHERE id=?",
                (int(knowledge_id),))
            row = c.fetchone()
            if not row:
                return {}
            out = dict(zip(cols, row))
        out["display_name"] = out.get("name") or ""
        out["has_content"] = bool(out.pop("obs_key", "") or out.get("file_path"))
        return out

    def get_user_mapping_batch(self, keys: list) -> list:
        keys = list(keys or [])[:200]
        by_platform: dict[str, list] = {}
        for k in keys:
            platform = str((k or {}).get("platform") or "").strip().lower()
            external = str((k or {}).get("external_id") or "").strip()
            by_platform.setdefault(platform, []).append(external)
        found: dict[tuple, str] = {}
        with self._lock:
            c = self._db.cursor()
            for platform, values in by_platform.items():
                column = self._MAPPING_COLUMNS.get(platform)
                if not column:
                    continue
                values = [v for v in dict.fromkeys(values) if v]
                if not values:
                    continue
                marks = ",".join(["?"] * len(values))
                c.execute(
                    f"SELECT {column}, user_id FROM {_t('unified_user_mapping')} "
                    f"WHERE {column} IN ({marks}) AND user_id IS NOT NULL "
                    f"AND user_id NOT IN ('', '0')", tuple(values))
                for ext, uid in c.fetchall():
                    found.setdefault((platform, ext), uid)
        out = []
        for k in keys:
            platform = str((k or {}).get("platform") or "").strip().lower()
            external = str((k or {}).get("external_id") or "").strip()
            uid = found.get((platform, external))
            out.append({"platform": platform, "external_id": external,
                        "user_id": uid, "matched": bool(uid)})
        return out

    # ---- Issue #3632：平台卡跨域只读 ----

    def get_repo_platform_cards(self, enabled_only: bool = True) -> list:
        """平台卡行（本实现在 mgmt 域内，读自有库真源）。

        复用 `mgmt.public.repo_platform_cards`（lib 命名查询 `repo_platform_cards`
        / `repo_platform_cards_all`）：单一真源、单一列白名单，本类不另写 SQL、
        不做二次投影（否则就成了第二份会漂移的口径）。
        """
        from src.domains.mgmt import public as _public  # noqa: PLC0415

        return _public.repo_platform_cards(enabled_only=bool(enabled_only))
    # ---- 安全密钥环跨域契约（A11） ----

    @staticmethod
    def _require_keyring_writer(operation: str) -> None:
        """密钥环写/DDL 只允许 mgmt 域或显式本地运维入口。

        runtime / insight / worker 等非 mgmt 域即使经 matrix_forces_lib 拿到
        Local 实例，也不得改 mgmt 域的安全配置表（最小权限；旧 kernel 直连
        时代没有这层边界）。

        ``caller_domain() is None`` 不再默认放行：CLI 入口（及单进程 main /
        测试夹具）必须显式开启进程内能力并设置 ``GRAPE_KEYRING_LOCAL_ADMIN=1``，避免未配置
        域角色的生产进程被当成「本地运维」。
        """
        from src.kernel.gsb.provider import caller_domain
        from src.kernel.security_audit import (
            KEYRING_LOCAL_ADMIN_ENV,
            KEYRING_LOCAL_ADMIN_VALUE,
            keyring_local_admin_enabled,
        )
        caller = caller_domain()
        if caller == "mgmt":
            return
        if caller is None and keyring_local_admin_enabled():
            return
        raise PermissionError(
            f"{operation} 仅允许 mgmt 域或显式本地运维入口"
            f"（{KEYRING_LOCAL_ADMIN_ENV}={KEYRING_LOCAL_ADMIN_VALUE}）调用（caller={caller}）")

    def get_security_keyring_raw(self) -> dict:
        """读 mgmt 自有表原始密文状态；异常按 unavailable 返回给调用方回退/告警。"""
        try:
            from src.kernel import db_registry
            with db_registry.read_cursor_for("mgmt") as c:
                row = c.execute(
                    f"SELECT value FROM {_t(_KEYRING_TABLE_NAME)} WHERE key_name=?",
                    (_KEYRING_META_KEY,)).fetchone()
        except Exception as e:  # noqa: BLE001 - 契约语义：DB/表不可用返回状态，不抛
            return {"state": "unavailable", "raw": "",
                    "error": f"{type(e).__name__}: {e}"}
        if row is None:
            return {"state": "absent", "raw": "", "error": ""}
        raw = str(row[0] or "")
        if not raw:
            return {"state": "absent", "raw": "", "error": ""}
        return {"state": "ok", "raw": raw, "error": ""}

    def save_security_keyring_raw(self, raw: str) -> str:
        """写入/更新 mgmt 自有表密文行（仅 mgmt/本地运维可写）。"""
        self._require_keyring_writer("save_security_keyring_raw")
        import time as _time
        import uuid as _uuid
        from src.kernel import db_registry
        now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
        try:
            with db_registry.cursor_for("mgmt", write=True) as c:
                row = c.execute(
                    f"SELECT id FROM {_t(_KEYRING_TABLE_NAME)} WHERE key_name=?",
                    (_KEYRING_META_KEY,)).fetchone()
                if row is not None:
                    c.execute(
                        f"UPDATE {_t(_KEYRING_TABLE_NAME)} "
                        "SET value=?, updated_at=? WHERE id=?",
                        (raw, now, row[0]))
                else:
                    c.execute(
                        f"INSERT INTO {_t(_KEYRING_TABLE_NAME)} "
                        "(id, key_name, value, updated_at) VALUES (?, ?, ?, ?)",
                        (_uuid.uuid4().hex, _KEYRING_META_KEY, raw, now))
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"security_keyring 写 DB 失败：{e}") from e
        return raw

    def ensure_security_keyring_table(self) -> None:
        """在 mgmt 自有库幂等建表（仅 mgmt/本地运维可写）。"""
        self._require_keyring_writer("ensure_security_keyring_table")
        from src.kernel import db_registry
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute(_KEYRING_TABLE_DDL)

    def verify_security_keyring_table(self) -> bool:
        """校验 mgmt 自有库存在密钥环表（复用 kernel 侧共享方言校验）。

        缺表由查询本身返回 False；连接/权限/驱动异常记录上下文 warning 后向上抛出，
        不再把数据库故障伪装成「表不存在」。
        """
        from src.kernel import db_registry
        try:
            with db_registry.read_cursor_for("mgmt") as c:
                return bool(_verify_keyring_table_on_conn(c))
        except Exception as e:
            log.warning(
                "security_keyring table verify failed (%s): %s",
                type(e).__name__, e,
            )
            raise

