# Issue #7748 Spec

## Objective
运行域模块归位与依赖收口：删除 `src/api` 的 `sys.modules` 兼容别名层，合并 `a2a_dispatch` 双模块，将 `qa_gate`、`pipeline_status`、`git_repo_api` 的 runtime 实现迁入 canonical domain，并落地导入边界棘轮门禁。

## Scope
- `docs/issue-7741/migration-map.md` 全量清单（别名 / 反向导入逐文件计数 / 双模块 / 归属判定）。
- 14 个别名文件全部删除，全仓调用点直连 canonical。
- 热路径：`qa_gate`、`pipeline_status` 迁入 `src/domains/runtime/`；`a2a_dispatch` 以 `src/domains/runtime/a2a_dispatch.py`（`A2ADispatchDeps`）为 canonical 合并，删除 api 副本；`git_repo_api` runtime VCS 传输实现迁入 `src/domains/runtime/vcs/git_repo_support.py`，API 路由层保留并 import canonical。
- 新增 `scripts/check_import_boundaries.py` + `configs/import_boundaries_baseline.json`，接入 `make lint`。
- 新增 `tests/scripts/test_check_import_boundaries.py`。

## Out of Scope
- Step 1-4 已收敛结构不动。
- Step 6 巨型文件拆分、Step 7 注释治理不做。
- 其余 `src/api` 辅助模块的后续迁移批次另建 issue 排期。

## Acceptance
- 清单全量覆盖 14 个旧别名与 132 个反向导入文件。
- 14 个旧别名文件删除后旧路径引用为 0。
- 热路径调用点同步更新，`python3 scripts/check_import_boundaries.py` 可执行，`make lint` 接入，存量不误伤、新增会拦截。
- 全量测试通过，PR 不自行合入 dev。
