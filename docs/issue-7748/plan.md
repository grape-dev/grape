# Issue #7748 Plan

## Steps
1. 扫描全仓，生成 `docs/issue-7741/migration-map.md` 全量清单与归属判定。
2. 删除 14 个 `src/api` 兼容别名文件，批量将 `src/tests/scripts` 调用点改为 canonical 直连。
3. `qa_gate`、`pipeline_status` 迁入 `src/domains/runtime/`，同步 worker manifest / selfcheck / 测试路径。
4. 合并 `a2a_dispatch`：api 派发实现并入 runtime canonical，删除 api 副本，全仓引用改 canonical。
5. 抽取 `git_repo_api` runtime 传输依赖闭包到 `src/domains/runtime/vcs/git_repo_support.py`，runtime 调用点改 canonical。
6. 新增导入边界门禁脚本、baseline 与单测，接入 `make lint`。
7. 运行 py_compile、定向测试、导入图前后计数与 lint/test 门禁。

## Rollback
按批次拆分 commit：别名删除 / 热路径迁移 / 门禁落地分别可回滚。
