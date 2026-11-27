# Issue #4807 任务拆解

- [x] 设备列表读取层：本机直连设备仅当关联已安装引擎数 > 0 时合成。
- [x] 手动刷新：完整探测快照落库，修复已卸载引擎 `installed` 不回落。
- [x] 周期探测循环：同口径完整快照落库。
- [x] 口径收口：`mgmt/user/local_runtimes.py::probe_and_persist_local_runtimes` 供手动刷新与
      周期循环共用；循环执行体提为模块级 `server_tasks.probe_local_runtimes_once`。
- [x] 新增测试（7 例）：
  - [x] 仅有未安装本机引擎 → 设备列表隐藏本机直连卡片。
  - [x] 引擎被探测恢复 → 同一卡片恢复在线，runtime 行 id 不新增（无重复设备）。
  - [x] 已安装但引擎离线（installed=1、healthy=0）→ 引擎卡片与设备卡片均保留。
  - [x] 凭据类 worker 设备（无引擎仍 active）不受影响。
  - [x] 手动刷新持久化未安装条目的完整快照。
  - [x] 周期循环执行体与手动刷新共用落库口径（完整快照 + 返回值只计已安装）。
- [x] `.github/workflows/lint.yml` 登记本单 7 例 pytest step（复审 Required）。
- [x] 运行相关测试 / lint / 架构检查。