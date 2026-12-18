"""本机直连引擎探测的共享编排（Issue #4807）。

手动刷新端点（``mgmt/routes/settings.py::refresh_agent_runtimes``）与 10 分钟周期探测
循环（``api/server_tasks.py::probe_local_runtimes_once``）此前各自维护一份
「发现引擎 → 子进程探测 → 扫描 local_skills → 落库」的实现，口径在 Issue #4807 里
分叉：一端只把已安装引擎落库、另一端受 ``if probed`` 限制，于是已卸载引擎的
``installed`` 标记不会回落 0，本机直连设备卡片该隐藏却不隐藏。

这里把该链路收口成单一实现，两处都调用本模块：

- 落库的是**完整探测快照**（含未安装引擎），让 ``installed`` 能回落 0；
  未安装条目在 ``save_agent_runtimes`` 里不会新增 runtime 行（见
  ``runtime/public`` 的完整快照 upsert 口径）。
- 返回值只计**已安装**引擎——手动刷新响应与循环日志沿用既有口径。

依赖方向：调用方在 mgmt 域（route / user 子域），runtime 侧实现经
``src.domains.runtime.public`` 惰性导入（与 settings 路由既有做法一致）。
"""
from __future__ import annotations

from src.kernel.host_identity import engine_host


def probe_and_persist_local_runtimes() -> dict:
    """探测本机引擎并把完整快照落库。

    Returns:
        ``{"probed": [...], "installed": [...]}`` —— ``probed`` 是完整探测结果
        （含未安装引擎，已落库），``installed`` 只含本机已发现的引擎。
    """
    # 架构复审 R3：mgmt 不得直连 runtime 内部模块，经 public 契约取判定。
    from src.domains.runtime.public import local_engine_recognition_disabled
    if local_engine_recognition_disabled():
        # Issue #6736：开关判定必须在发现/探测之前——此前的落库阶段闸门挡不住
        # 发现期间已拉起的本机引擎子进程。
        return {"probed": [], "installed": []}

    from src.domains.runtime.public import discover_runtimes
    from src.domains.runtime.public import probe_local_engines
    from src.domains.runtime.public import scan_local_skills_with_detail
    from src.domains.mgmt.user import db as user_db

    probed = probe_local_engines(discover_runtimes())
    installed = [r for r in probed if r.get("installed")]

    # 扫描本机 local_skills 详情并注入（仅已安装引擎）
    for r in installed:
        _name = (r.get("name") or "").strip().lower()
        r["local_skills_detail"] = scan_local_skills_with_detail(_name)
        r["local_skills"] = [s["name"] for s in r["local_skills_detail"]]

    # Issue #4807：完整快照落库（含未安装引擎）→ 已卸载引擎 installed 回落 0，
    # 设备列表据此隐藏本机直连卡片；未安装条目不会新增行。
    if probed:
        user_db.save_agent_runtimes(probed, host_name=engine_host())
    return {"probed": probed, "installed": installed}
