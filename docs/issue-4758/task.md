# Task: Issue #4758

- [x] 新增凭据归一模块（进程 + shell shim）。
- [x] agent 任务 env 归一接入。
- [x] executor ACP / 通用执行链归一 + shim + 收尾清理。
- [x] POSIX/Windows 启动脚本归一导出与异常非零退出。
- [x] install-worker.sh 生成脚本同步。
- [x] grape-cli-reference 凭据通道登记。
- [x] 四态 + shim + 启动脚本行为测试。
- [x] 现有凭据/任务 env 回归测试。
- [x] 复审整改：F1 凭据优先级文档校正 + 陈旧文件刷新 + CLI 通道断言；F2 空 cwd；F3 四实现同口径；
      F5 lint.yml 登记；F6 脚本形态 × 生命周期矩阵。
- [x] 第三轮 QA 整改（12-23 报告）：A9/F1 凭据文件归属隔离（仅任务 cwd 下 `.grape-sess-*.tok`
      可刷新，共享 worker 凭据只告警不改写并从任务 env 移除通道）；C3/F3 结构化审计
      （覆写/跳过/失败、shim 创建、凭据与任务 env 清理、任务 env 落盘）；CS4-21 `.sync` 临时
      文件失败清理；CS2-01 复用 `ENV_FILE_PREFIX`；PR 分支 rebase 到 dev 丢弃无关 issue 提交。
