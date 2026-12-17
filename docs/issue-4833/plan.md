# 方案设计：Issue #4833 — stage 子进程独立进程组与 pid 判活复用

## 方案概述

在 `src/domains/runtime/engine/` 新增唯一共享实现 `run_stage_process.py`，把
「脱离启动 / run.json pid 判活 / 复用或重发 / 终态收敛 / 轮询载荷」收敛为一处口径，
由 vod 运行时在 stage 启动点与 `step/{stage}/run` 入口复用。原子读写复用
`run_stage_meta` 的 `read_json` / `atomic_write_json`，状态词汇复用其
`running/success/failed` 与 `is_terminal_status`，不另造一套。

路由、`run_analysis` 入口与 run 目录约定不在本仓（与 #5217 / #6082 同一接入边界），
本仓交付共享组件 + 接入契约 + 回归。

## 交付物

| 文件 | 说明 |
|------|------|
| `src/domains/runtime/engine/run_stage_process.py` | 唯一实现：detached spawn、pid/pgid/cmdline 判活、复用/单次重发决策、终态收敛、meta 路径载荷、文件级门面 |
| `docs/issue-4833/integration.md` | vod 侧接入契约（启动 / step/run / 收敛 / 响应）+ 消费方改动 + 验收映射 + 跨仓声明 |
| `tests/runtime/test_issue_4833_run_stage_process.py` | run/stage 级用例：父进程退出存活、活/死/僵尸判活与回收/pid 复用、单次重发、并发不重复拉起、先落盘后终态、meta 路径、旧格式兼容 |

## run.json 字段（本单新增/复用）

```
runs/<id>/<stage>/run.json
├── status / state            # 复用 run_stage_meta 的 running/success/failed
├── pid / pgid                # 新增：stage 子进程与独立进程组
├── started_at                # 新增：本轮启动时间
├── cmdline                   # 新增：/proc/<pid>/cmdline 校验前缀
├── redispatch_count          # 新增：自动重发计数（上限 1）
├── exit_code / finished_at   # 收敛时写入
├── error                     # 收敛失败原因
└── <旧字段>                  # 原样保留，向后兼容
```

## 关键设计决策

1. **独立会话**：`spawn_detached` 固定 `start_new_session=True`，stdin 为
   `DEVNULL`、stdout/stderr 落文件，父进程退出不会关闭子进程的管道。
2. **pid 是唯一事实源**：`run.json` 的 `pid/pgid/cmdline` 决定复用还是重发，
   不引入 DB 或外部锁表。
3. **三重判活**：`os.kill(pid, 0)` + 进程组一致 + `/proc/<pid>/cmdline` 前缀；
   僵尸（`Z`/`X`）不算存活；pid 存活但身份不符视为 stale（可重发）。
   无 `/proc` 的平台放弃 cmdline 校验而保留进程组口径，宁可复用不重复拉起。
4. **单次重发**：`plan_stage_dispatch` 只允许 `redispatch_count < max_redispatch`
   时重发；额度用尽收敛失败，不再拉起。
5. **派发串行化**：`dispatch_stage_process` 在 stage 级进程内锁 + best-effort
   `fcntl` 文件锁内完成「判定 → 拉起 → 记录」，并发请求最多拉起一次。
6. **先落盘后终态**：`finish_stage_process` 先执行调用方的 `flush` 钩子，再写终态；
   钩子异常同样写失败终态并记录 `error`，杜绝残留 running。
7. **可轮询载荷**：`poll_payload` 返回当前状态与绝对 `meta.json` 路径，供
   `step/run` 直接透出。

## 验证

```bash
python3 -m pytest tests/runtime/test_issue_4833_run_stage_process.py -q
python3 -m pytest tests/runtime/test_issue_5217_run_stage_meta.py -q
python3 scripts/check-arch.py
make lint
```