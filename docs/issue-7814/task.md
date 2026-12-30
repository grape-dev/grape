# Tasks: Issue #7814

- [x] 核对 Issue #7814 正文、Spec 评论与基线代码，定位 bwrap 单布尔探测根因
- [x] 在 `scripts/install-worker.sh` §5.5 实现 `missing` / `present-but-limited` / `usable` 三态探测与分流
- [x] 补齐 dnf 包管理器分支并保留 apt-get/yum 与 setuid 处理
- [x] 核对 `agent.py::_perform_upgrade` 自动升级复用安装器路径与三态语义
- [x] 新增 `tests/runtime/test_install_worker_bwrap_tristate.py` 覆盖五类场景 × 首次/重复升级 × apt/dnf/yum
- [x] 运行脚本语法检查与相关 pytest 套件，确认新增用例全绿
- [x] 落盘 spec/plan/task 文档
- [x] 完成五轴自审查、增量敏感扫描与脚本版本兼容自检
- [x] 提交、推送并创建 PR（base=dev），在 Issue 评论告知并通知 QA
