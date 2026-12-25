"""MgmtService 契约接口（Issue #699 Phase 2 空壳）。

Runtime/Insight 进程对管理域（grape_mgmt schema）的跨域只读/读写访问统一收口。
实现（Local/Remote provider）Phase 5 填充：src/domains/contracts/local/mgmt_local.py 等。

接口清单依据 design §4.4 跨域共享表分析与 §7 契约定义。
"""
from abc import ABC, abstractmethod
from typing import Any


class MgmtService(ABC):
    """管理域服务契约——供 Runtime（Event/Worker）与 Insight 调用。"""

    @abstractmethod
    def authz_check(self, payload: dict) -> dict:
        """授权 PDP 判定（只读语义；mgmt 本地执行，远端经 GSB authz/check）。"""

    @abstractmethod
    def vcs_role_parse_member_event(self, provider: str, repo_key: str,
                                    event_header: str, payload: dict) -> dict | None:
        """VCS 成员事件解析（纯解析；mgmt 本地执行）。"""

    @abstractmethod
    def vcs_role_handle_member_event(self, provider: str, repo_key: str,
                                     event_header: str, payload: dict) -> dict:
        """VCS 成员事件入队/待映射登记（mgmt 本地执行，写 authz 库）。"""

    @abstractmethod
    def vcs_role_repo_scope_for(self, repo_key: str) -> str:
        """repo_key → authz 作用域（mgmt 本地解析）。"""

    @abstractmethod
    def vcs_role_migrate_repo(self, old_repo_key: str, new_repo_key: str, *,
                              old_scope: str = "", new_scope: str = "") -> dict:
        """仓库改名后迁移 authz 快照与绑定（mgmt 本地执行，写 authz 库）。"""

    @abstractmethod
    def vcs_role_enqueue_repo_users(self, repo_key: str, *, trigger: str = "",
                                    extra_users=None) -> int:
        """仓库改名/组织变更后为用户入队 VCS 角色同步（mgmt 本地执行）。"""

    @abstractmethod
    def get_repo_webhook_config(self, repo_key: str) -> dict:
        """B 校验 webhook token——返回 repo_key, webhook_token, bot_username, org_id, webhook_id。

        webhook_id 为平台记录的 hook id（Issue #3906），仅供拒绝日志诊断，不参与验签。
        """

    @abstractmethod
    def get_agent_session(self, repo_key: str, agent_type: str) -> dict:
        """B 路由判定——返回 runtime_id, skill, skill_id。"""

    @abstractmethod
    def get_scene_config(self, repo_key: str) -> list:
        """B 读取场景节点——返回 scene_id, nodes_json, work_branch, deploy_url 列表。"""

    @abstractmethod
    def get_scene_pool_engine_ids(self, scene_id: str) -> list:
        """C 引擎选择——返回场景绑定的引擎 ID 列表。"""

    @abstractmethod
    def verify_session_token(self, token_hash: str) -> dict:
        """C Worker 鉴权——返回 credential_id, scope, owner_id。"""

    @abstractmethod
    def get_bot_config(self, repo_key: str) -> dict:
        """B/C 读取 Bot 配置——bot_token, bot_username。"""

    @abstractmethod
    def get_skill(self, skill_id: str) -> Any:
        """技能加载——返回技能定义（Phase 5 细化返回结构）。"""

    # ---- P2 服务接口补齐（N6/N8/N9/N10，mgmt 只读白名单） ----

    @abstractmethod
    def get_repo_bundle(self, repo_key: str) -> dict:
        """N6 仓库聚合：配置 + 凭据「有/无」+ webhook 配置 + 场景，一次返回。"""

    @abstractmethod
    def get_account(self, account_id: str) -> dict:
        """N8 账号只读（id/username/display_name/status/org_id，限字段）。"""

    @abstractmethod
    def get_knowledge(self, knowledge_id: int) -> dict:
        """N9 知识条目元数据（替代 agent_shared_knowledge 直读）。"""

    @abstractmethod
    def get_user_mapping_batch(self, keys: list) -> list:
        """N10 批量外部身份 → user_id（platform+external_id，批量 ≤ 200）。"""

    # ---- Issue #3632：平台卡跨域只读（仓库平台描述的权威源在 mgmt 域） ----

    @abstractmethod
    def get_repo_platform_cards(self, enabled_only: bool = True) -> list:
        """平台卡行（`grape_t_repo_platforms`）：provider/name/dialect/host/… 白名单列。

        为什么进契约而不是让 runtime 直读表：3 库 4 进程下该表归 mgmt 域，
        其它进程没有它的库（拆库拓扑）或只有陈旧副本（单库回落到别的库）。
        凭据列（bot_token_enc / client_*_enc）**不出域**，由 mgmt 侧原语保证。
        """

    # ---- 安全密钥环跨域契约（A11）：所有域进程经本契约访问 mgmt 自有表 ----
    # mgmt 恒走 Local Provider（禁止矩阵强制 lib）；Remote 四个方法全部显式 fail-closed，
    # 不提供 mgmt 内部 HTTP 读取端点，避免扩大高敏配置攻击面。

    @abstractmethod
    def get_security_keyring_raw(self) -> dict:
        """读取 `grape_t_security_keyring` 原始密文状态（仅 Local/mgmt 可用；Remote 显式失败）。

        返回 ``{"state": "ok"|"absent"|"unavailable", "raw": str, "error": str}``；
        只返回密文行，不返回明文配置，不直接暴露表名/SQL 给调用域。
        Remote Provider 不实现远程读取，调用即抛 ``RuntimeError``（无内部 HTTP 端点）。
        """

    @abstractmethod
    def save_security_keyring_raw(self, raw: str) -> str:
        """写入/更新 `grape_t_security_keyring` 密文行并返回 raw（仅 Local/mgmt；Remote 显式失败）。

        Local 内校验调用方域：仅 mgmt 域或本地运维 CLI/测试可写；runtime/insight/worker
        抛 ``PermissionError``。Remote 调用即抛 ``RuntimeError``。
        """

    @abstractmethod
    def ensure_security_keyring_table(self) -> None:
        """在 mgmt 自有库幂等创建密钥环表（仅 Local/mgmt；Remote 显式失败）。"""

    @abstractmethod
    def verify_security_keyring_table(self) -> bool:
        """校验 mgmt 自有库存在密钥环表（仅 Local/mgmt；Remote 显式失败）。"""

