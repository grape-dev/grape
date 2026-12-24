# Task: Issue #7034 — 工具链基线对齐

- [x] 抬 `GRAPE_CLI_MIN_VERSION` 到 `(0,3,4)`，新增 `MIN_PYTHON=(3,12)`
- [x] 启动核对增 python 下限，共用 `WARN toolchain:`
- [x] 打包侧拒绝低于部署门的 grape 轮子
- [x] 安装脚本解释器下限 3.12 + 离线轮子版本闸/按文件安装
- [x] 移除陈旧 `wheels/grape-0.1.5` 轮子
- [x] drift 脚本 import 同源常量 + 版本闸
- [x] Dockerfile python3 构建期自断言
- [x] 任务解释器解析不写死 `/opt/grape`，覆盖 coding
- [x] 新增 `scripts/check_runtime_baseline.py` 并接入 `check-all.sh`
- [x] 新增/更新测试（常量、版本闸、python 告警、轮子下限、回归门禁）