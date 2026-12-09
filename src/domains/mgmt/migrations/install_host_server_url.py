"""安装机自报控制器地址（migration 202612070006）。

背景（2026-12-07 一审实案）：一键安装失败 `install-worker.sh exit code 1`，真因是
任务下发的 `--server` 取了全局 `server_base_url`（公网 EIP（文档示例 `203.0.113.10:8080`）），而
目标安装机在内网、到该 EIP 超时（同 token 打内网地址，文档示例 `192.0.2.85:8080`，是 200）。填 EIP
伤内网机、填内网伤外网机——「哪台机器能到哪个地址」是机器的事实，不是控制台的全局事实。

本迁移只加一列：`grape_t_install_hosts.last_server_url`——机器在 claim 时自报它
bootstrap 用的那个 origin（`PULL_WORKER_SERVER_URL`，必然可达），控制器按
`install_host_base_urls` 白名单校验后落库；派单时优先用它，空了再回落到配置默认值。

为什么必须白名单（安全）：`--server` 决定解密后的**用户 rta_ token 交给谁**。盲信机器
自报 = 一台被拿下的安装机可把后续用户的 token 引到自己的域名。故只接受与白名单
精确相等的 origin（scheme+host+port，无路径），否则丢弃并 warn。

版本号 202612070006：rebase 到 dev 尖端（83c5807ef6）后原号 202612070001 已被
skill-custom-vars-schema 占用、202612070004 让位给 install_pool_tables，按 #3759 口径顺延。幂等：列已在则不写；新装库由
`_INSTALL_HOSTS_DDL` 直接建出。
"""
from __future__ import annotations

from src.domains.mgmt.migrations.install_pool_tables import HOSTS_TABLE

COLUMN = "last_server_url"
COLUMN_DDL = "TEXT NOT NULL DEFAULT ''"


def ensure_install_host_server_url() -> None:
    """幂等补列（存量库）；owner 域 = mgmt。"""
    from src.kernel.config import log
    from src.kernel.ddl_safety import ensure_column
    from src.kernel.session_manager import db, db_lock

    try:
        from src.kernel import table_ownership as _own
        if _own.should_skip(HOSTS_TABLE):
            log.info(f"[DDL_SKIP] {HOSTS_TABLE}.{COLUMN}: owned by mgmt, skipped in this domain")
            return
    except Exception as _e:  # noqa: BLE001 - ownership list unavailable: treat as own-domain
        log.warning(f"table_ownership unavailable, treating {HOSTS_TABLE} as own-domain: {_e}")

    with db_lock:
        c = db.cursor()
        ensure_column(c, HOSTS_TABLE, COLUMN, COLUMN_DDL)
        db.commit()


def verify_install_host_server_url() -> None:
    """Post-check：列在位，否则不盖章（下次启动重试）。"""
    from src.kernel.ddl_safety import table_info_rows
    from src.kernel.session_manager import db as conn

    present = {row[1] for row in (table_info_rows(conn.cursor(), HOSTS_TABLE) or [])}
    if not present:
        raise RuntimeError(f"{HOSTS_TABLE} missing (post-check failed; not stamped)")
    if COLUMN not in present:
        raise RuntimeError(
            f"{HOSTS_TABLE}.{COLUMN} missing after migration (post-check failed; not stamped, "
            f"retried next startup)")