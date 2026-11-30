# Issue #4807 任务拆解

- [x] 设备列表读取层：本机直连设备仅当关联已安装引擎数 > 0 时合成。
- [x] 设备视图尾部整卡剔除：本机 host 设备（复用 `engine_mounts_to_credential`/`local_engine_device_name`）
      且挂载引擎无任何 `installed=1` → 剔除；凭据行/runtime 行保留（口径修订返工）。
- [x] 引擎列表 `credential_id=0` 分支补 `installed` 过滤：未安装本机行与种子锚行不展示，DB 行保留。
- [x] 手动刷新：完整探测快照落库，修复已卸载引擎 `installed` 不回落。
- [x] 周期探测循环：同口径完整快照落库。
- [x] 口径收口：`mgmt/user/local_runtimes.py::probe_and_persist_local_runtimes` 供手动刷新与
      周期循环共用；循环执行体提为模块级 `server_tasks.probe_local_runtimes_once`。
- [x] 新增测试（12 例）：
  - [x] 仅有未安装本机引擎 → 设备列表隐藏本机直连卡片。
  - [x] 引擎被探测恢复 → 同一卡片恢复在线，runtime 行 id 不新增（无重复设备）。
  - [x] 已安装但引擎离线（installed=1、healthy=0）→ 引擎卡片与设备卡片均保留。
  - [x] 凭据类 worker 设备（无引擎仍 active）不受影响。
  - [x] 手动刷新持久化未安装条目的完整快照。
  - [x] 周期循环执行体与手动刷新共用落库口径（完整快照 + 返回值只计已安装）。
  - [x] 自注册 host 凭据（device_name=engine_host()）在本机无已安装引擎时整卡隐藏。
  - [x] 同一 host 凭据卡在引擎重装后恢复且在线，复用原 runtime 行。
  - [x] installed=1、healthy=0 → host 凭据卡保留并显示离线。
  - [x] 远端 worker 凭据设备不受本机整卡剔除影响。
  - [x] 引擎列表 `cid=0`/`installed=0` 行不展示（对照组 installed=1 照常展示）。
- [x] `.github/workflows/lint.yml` 登记本单 pytest step（复审 Required）。
- [x] 运行相关测试 / lint / 架构检查。