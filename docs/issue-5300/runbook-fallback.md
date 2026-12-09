# Issue #5300 降级指引：后台化结果为空时的重试判定

适用于 coding/agent 任务中长命令（`git push`、`pytest`、安装类命令）超过阈值被
后台化、返回 `[process: ...]` 快照但输出文件暂不可读的场景。

## 判读顺序

1. **先看结果是否已落盘**：快照尾部是否出现 `[exit code: N]`。
   - 有退出码 → 以退出码判定，无需重试。
   - 无退出码 + `[result unknown]` → 进程可能仍在运行或等待超时，进入下一步。
2. **核对真实状态，不要立刻重试**：
   - `git push`：`git ls-remote origin <branch>` 比对远端 ref 是否已更新；
     PR 场景用 `grape git-repo pulls get --owner <owner> --repo <repo> --number <PR>` 核对。
   - 文件/构建类：检查 `[log: <stdout.log>]` 指向的日志尾部与产物是否已生成。
3. **确认未生效再重试**：远端 ref 未更新（且本地无并发写）时才可重试；
   远端已更新说明首次已成功，禁止再次 push。

## 明确禁止

- 禁止在结果未知时重复执行 `git push`：首次成功后的重试会因远端 ref 已更新返回
  `remote: error: cannot lock ref ... is at ... but expected ...`，这是重复推送的
  预期结果，不代表首次失败。
- 禁止把 `cannot lock ref` 直接判为失败并触发回炉：它是「首次已成功」的强信号。

## 配置开关

- `HWCLOUD_PROCESS_WAIT_SECONDS`：包装层等待 `exit.code` 落盘的上限（默认 120s）。
  慢网络 push 可调大；置 0 关闭等待（恢复旧行为，不推荐）。