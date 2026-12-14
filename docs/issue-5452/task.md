# Task: Issue #5452

- [x] T1 资产路径单一事实源 `asset_paths.py`
- [x] T2 SkillMaterializer / KnowledgeMaterializer 物化与占位符同源
- [x] T3 CloudSandboxSink 转发资产目录，旧 sink 回退 repo 根
- [x] T4 CubeSandbox `_ensure_workspace_dirs` 迁资产目录 + 建箱钩子提前执行
- [x] T5 幂等 `ensure_repo()`（空目录/复用/切分支/可选 clone）
- [x] T6 遗留 repo 根平台资产迁出，保证 repo 可直接 clone
- [x] T7 bootstrap 耗时结构化日志字段
- [x] T8 coding runbook 取码标准流程
- [x] T9 新增/更新测试覆盖资产解耦与幂等 ensure
- [x] T10 全量测试 + lint + arch 检查
- [x] T11 复审整改：ensure_repo 失败传染到 configure_repo（REQ-D08）、遗留资产原子迁移 + 退出码校验、bootstrap 探针缺席记 unknown、repo 路径收敛 asset_paths、skill 目录推导单源、两套件纳入 lint workflow（REQ-D15）
