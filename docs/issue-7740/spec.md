# Issue #7740 需求文档（Spec 摘要）

目标：Windows 工作区下分支守卫 pre-push 钩子能稳定暂存 stdin 并执行租约/漂移校验，不再因临时目录不可写静默 fail-open。

范围：
- `install_pre_push_hook` 生成的 shell 钩子模板：临时目录解析、初始化、唯一文件与失败处置；
- 临时目录选择顺序：平台注入 `TASK_TMPDIR`/`SESSION_DIR` → `TMPDIR` → Windows `TEMP`/`TMP` → 工作树 `.tmp`/`.git`；
- 兼容 Windows 反斜杠/盘符路径与 MSYS 路径；
- 全部候选不可写时输出结构化错误并阻断；
- 递增 `HOOK_TEMPLATE_VERSION` 触发存量 worktree 重装；
- 新增 Windows 回归测试。

不做：不修改 runtime 会话临时目录注入本身，不改变租约/漂移判定算法，不改变正常通过时的判定结果。