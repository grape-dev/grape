# 全仓锁获取顺序契约

本文是 Grape 运行时锁获取顺序的权威说明。新增或修改任何持锁代码前先读这里；
代码中的模块 docstring（`src/kernel/session_manager.py`、`src/kernel/owner_db.py`）
与本文表达同一契约，任何一处改动都必须同步。

## 唯一顺序

```
session_manager.db_lock → event_lock → 域级 owner_lock
```

- `db_lock`：`src/kernel/session_manager.py` 的进程级 DB 互斥（`TrackedRLock`），
  保护进程主库连接上的多语句/提交段落。
- `event_lock(seq)`：`src/kernel/lock_instrument.py` 的事件级终态锁，同一事件的全部
  终态写者共用。
- 域级 `owner_lock(domain)`：`src/kernel/owner_db.py` 的域连接互斥；仅在连接落到该域
  自有连接时由 `db_pair` 返回。连接回落进程主库时 `db_pair` 返回的就是 `db_lock`，
  两者是同一连接上的互斥替代，不会同时持有。

允许的嵌套只能按上面的方向进行：已经持有靠前的锁，才可以再获取靠后的锁。

## ABBA 禁令

**禁止反向嵌套。** 先持有 `event_lock` / `owner_lock` 再获取 `db_lock`，与
`db_lock → event_lock` / `db_lock → owner_lock` 形成 ABBA，两个并发路径可互相等待
到超时或永挂。同样禁止在同一临界区内先取靠后的锁、再回头取靠前的锁。

需要同时在两把锁下完成的工作，按上面的顺序一次取齐；无法按顺序完成时，把数据在
锁外准备好，再进入短临界区，而不是改变获取方向。

## 事故与实例

2026-11-19 两次全站卡死：`src/domains/mgmt/routes/scenes.py` 的候选集派生需要读平台
卡（内部取 `db_lock`），而调用方已先持有 `db_lock`，方向相反形成 ABBA。修复是把候选
集在 `db_lock` 之前算完，锁内只留一条纯 SELECT。

同一类问题也出现在 `src/domains/mgmt/pipeline_config.py`：`_get_scene_columns()` 曾
先持列缓存锁再取 `db_lock`，与已持 `db_lock` 的调用方反序。现在 `SHOW COLUMNS` 只在
`db_lock` 下探测并做进程级缓存，列缓存锁只保护写回，两把锁不嵌套。缓存按域连接代次
与「是否回落进程库」失效（`_OwnerDB.connection_identity`），探测失败不发布，下次调用
重探。

## 核对结论

全仓 `db_lock` / `event_lock` / `owner_lock` 使用点按上述方向核对：现有嵌套均为
`db_lock → event_lock` 或 `db_lock → owner_lock`，未发现反向嵌套的 ABBA 反例。
`event_lock` 与 `owner_lock` 之间当前没有嵌套使用点；若将来需要，只能
`event_lock → owner_lock`，且必须已有 `db_lock` 在最前。

## 守卫

- `scripts/check_db_lock_external_io.py`：锁内不得做外部 IO（VCS/通知/子进程等），
  提交前门禁要求全仓 0 命中。
- 文档与关键顺序变更由 `tests/` 下对应回归用例断言，防止实现与契约再次漂移。
