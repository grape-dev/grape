# 任务拆解：Issue #4833

| # | 任务 | 状态 |
|---|------|------|
| 1 | 现状核对：`grep -rn "run_analysis\|step/{stage}\|/api/vod" src/`；确认启动点 / step/run / run 目录不在本仓（#5217 / #6082 同型接入边界） | ✅ |
| 2 | RED：`tests/runtime/test_issue_4833_run_stage_process.py`（模块不存在 → ImportError 留证） | ✅ |
| 3 | T1 独立进程组：`spawn_detached` 固定 `start_new_session=True`、stdin DEVNULL、I/O 落文件 | ✅ |
| 4 | T2 run.json 状态扩展：`pid/pgid/started_at/cmdline/redispatch_count`，保留旧字段，原子写 | ✅ |
| 5 | T3 判活与复用/重发：`/proc` cmdline + 进程组二次校验，活→复用、死→单次重发、额度用尽→收敛失败；stage 级锁防并发重复拉起 | ✅ |
| 6 | T4 异常收敛：`finish_stage_process` 先 `flush` 后终态；落盘失败同样写 failed 终态；`converge_dead_process` 供重启清理收敛死进程 | ✅ |
| 7 | T5 可轮询 meta 路径：`poll_payload` 返回状态 + 绝对 `meta.json` 路径 | ✅ |
| 8 | T6 测试：父进程退出存活、活/死/僵尸/pid 复用、单次重发、僵尸判活与回收、并发串行、先落盘后终态、meta 路径、旧格式兼容（38 passed） | ✅ |
| 9 | 契约文档：`docs/issue-4833/{spec,plan,integration}.md`（vod 接入 / 消费方改动 / 验收映射 / 跨仓声明） | ✅ |
| 10 | 回归：`scripts/check-arch.py`、`make lint`、相邻 #5217 用例 | ✅ |
| 11 | 建 PR（base=weekly-mys）+ Issue 评论 + A2A 交办 qa | ⏳ |
| 12 | vod 侧接线与部署取证（独立进程组 / step/run 判活 / 退出收敛 / 响应 meta） | ⏳ 本仓范围外 |