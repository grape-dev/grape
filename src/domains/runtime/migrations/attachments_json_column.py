"""agent_tasks.attachments 附件派发清单补列（迁移 202612090003，Issue #4555）。

背景：任务派发只把附件文件名/签名 URL 注入 prompt，附件实体从不落任务工作目录，
agent 只能回退解析评论签名 URL 再下载（Issue #2123 反馈，后台 id 4721）。

- ``attachments TEXT DEFAULT '[]'``：入队时由 ``_attach_list`` 生成的附件清单
  （``filename/url/size/is_image/expires_at/storage_key/local_path``），
  worker ``_execute_task`` 与 direct ``_materialize_direct_workdir`` 据此把附件
  原子物化到 ``{ws}/attachments/``，并在 prompt 中引用真实存在的本地路径。
- 新装库由 ``runtime/schema_ddl._AGENT_TASKS_DDL`` 直接带列，本迁移只服务存量库
  （legacy 轨道已盖 stamp，不会执行）。

归属：agent_tasks 归 runtime（configs/table_ownership.json），补列 SQL 住本域
migrations 下；注册由 src/api/db_setup.py 引导器做（字面量登记）。

取号：#3759 口径——rebase 到基线 weekly-mys@34026471ba 后已占用末号 202612090001，
原取 202612090002；并入 integrate/batch2 时该号已被 Issue #5237
credential-multi-repo-bindings 占用，顺延取 202612090003（原号 202612080001 被基线
repo-host-failures 改名迁移占用）。

失败语义（对齐 202611280008）：非 owner 库（表缺失/跨库只读视图）→ 跳过不盖章，
由 runtime 库收敛后下次启动重试；属主域守卫命中 → 显式抛错；post_check 探列齐全才盖章。
"""
from __future__ import annotations

from src.kernel.config import log

TABLE = "agent_tasks"
COLUMN = "attachments"
COLUMN_DDL = "TEXT DEFAULT '[]'"


def add_attachments_json_column(conn=None) -> None:
    """幂等补 ``agent_tasks.attachments``（owner 域=runtime）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        # 三库拓扑：agent_tasks 归 runtime 基表；非 owner 库是跨库视图，跳过等 owner 补。
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            log.info(f"202612090003: {TABLE} 在本库非基表，{COLUMN} 由 runtime owner 库补齐")
            return
        ds._ensure_column(c, TABLE, COLUMN, COLUMN_DDL, strict=True)
        conn.commit()


def verify_attachments_json_column(conn=None) -> None:
    """后置校验：owner 基表含该列才盖章（Issue #3648 口径）。"""
    from src.api import db_setup as ds
    from src.kernel.session_manager import db, db_lock

    if conn is None:
        conn = db
    with db_lock:
        c = conn.cursor()
        if not ds._table_present(c, TABLE) or not ds._is_base_table(c, TABLE):
            return
        if not ds._uc_has_column(c, TABLE, COLUMN):
            raise RuntimeError(
                f"202612090003 post_check 未收敛：{TABLE} 缺列 {COLUMN}"
                f"（不盖章，下次启动重试）")
    log.info(f"202612090003 post_check 通过：{TABLE}.{COLUMN} 在位")
