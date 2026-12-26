# 安全密钥自动轮换与热加载（jwt / admin_jwt / llm_broker）

一句话：Grape 内置了 `security_rotation` 组件：对 `configs/security.json` 里的 `jwt` / `admin_jwt` /
`llm_broker` 三域密钥池做**定期轮换 + 宽限期保留 + 到期清理**，由 mgmt 进程内的调度器执行，也可用 CLI
手动操作；配置池与 `key_rotation` 策略约 1 秒内热加载。**自动轮换必须先显式声明 `mode`**（单机
`single_host` 或多实例 `shared`）；多主部署还必须让所有签发/验签方共享同一份 `security.json`（同一
realpath/挂载），否则保持自动轮换关闭。`credential_keys` 不在此列（需 011 类数据重封）。

## 1. 范围与边界

* 组件：`src/kernel/security_rotation/`（包入口 `__init__.py`，职责模块见 `rotation-module-design.md`）；内置调度：`src/api/main.py`（单进程）与
  `src/api/grape_server.py`（四进程 mgmt）；命令行：`scripts/rotate_security_keys.py`。
* 轮换域：`jwt`（用户面签名密钥）、`admin_jwt`（管理端签名密钥）、`llm_broker`（LLM 代理票据 HMAC 密钥）。
  组件只读写各域密钥块的 `secret_keys` / `kid_current`、运行态 `last_rotated_at` / `retire_after` 与
  shared 模式的 pending 字段，不解释 secret 的具体用途。
* **自动轮换的四个条件**：`key_rotation.enabled=true`、`key_rotation.mode` 显式且合法
  （`single_host` / `shared`）、域 `enabled=true`、该域已配置 config 池（`secret_keys` 非空且
  `kid_current` 在池内）。**`mode` 未声明（`""`）或非法时自动轮换不执行**：`--run-due` 报错退出 1、
  调度器告警并不写配置；`enabled=false` 时全部跳过（即使 mode 未声明/非法）。
* env 兼容回退的域（未配 `secret_keys`，使用 `JWT_SECRET` / `ADMIN_JWT_SECRET` /
  `GRAPE_LLM_TOKEN_SECRET`）**跳过、不自动转池**；`--status` 会标 `env_fallback=true`。
* **`credential_keys` / `credential_kdf_salt` 不纳入自动轮换**：`credential_keys` 换钥不是“换一把钥匙”
  而是存量数据重封（011 及后续迁移），且 `credential_crypto` 对密钥环有进程内 latch，改它需重启 + 重封
  存量；`credential_kdf_salt` 写出 `hkdf2-` 信封后再改会使旧信封不可解。手工/自动轮换都不触碰这两个
  字段（见 `docs/security/credential-key-separation.md`）。
* 自动轮换**不会**修改 env 回退、不会自动把配置分发到其它机器/容器/数据面；多实例拓扑见 §3/§7。
* 策略默认全部关闭（`enabled=false`、`mode=""`、各域 `enabled=false`）；自动轮换在关闭/跳过时不写任何
  文件、不产生备份与锁文件（手动 `--rotate`/`--prune` 不受自动开关约束，见 §5）。

> 术语：本文中的“告警/只告警”指进程 WARN/ERROR 日志与 `--status` 信息。轮换已接入独立 Metrics、Traces、
> feature 级 Profile 标签与告警规则（B-02 代码整改完成）；生产阈值实测/演练证据仍待补（见 §9），
> 在回填实测前不要把规则存在等同于已完成生产告警验收。

## 2. 策略与运行态字段

### 2.1 `configs/security.json` → `key_rotation`

```json
{
  "key_rotation": {
    "enabled": false,
    "mode": "",
    "propagation_seconds": 5,
    "check_interval_minutes": 60,
    "domains": {
      "jwt":         { "enabled": false, "interval_days": 30, "grace_days": 30 },
      "admin_jwt":   { "enabled": false, "interval_days": 30, "grace_days": 30 },
      "llm_broker":  { "enabled": false, "interval_days": 30, "grace_minutes": 70 }
    }
  }
}
```

| 字段 | 默认 | 说明 |
|---|---|---|
| `key_rotation.enabled` | `false` | 全局总开关；`false` 时自动轮换全部跳过（含手动 `--run-due`） |
| `key_rotation.mode` | `""` | 多实例安全模式：`""` 未声明（自动不执行；手动按单机原子）；`single_host` 单机单写者；`shared` 多实例共享配置（DB leader + 两阶段）；其它值为非法枚举（自动不执行、手动报错），见 §3 |
| `key_rotation.propagation_seconds` | `5` | shared 两阶段中 stage 后等待其他实例/进程加载新池的秒数；≥ 0；必须覆盖所有验签方（含 external/Rust 数据面）的热加载/缓存时间；`0` 仅在所有验签方立即读取新配置时使用 |
| `key_rotation.check_interval_minutes` | `60` | 调度器轮询/检查周期（分钟）；必须 > 0 |
| `domains.<域>.enabled` | `false` | 该域自动轮换开关（还要全局开启 + mode 合法） |
| `domains.<域>.interval_days` | `30` | 轮换周期（天）；必须 > 0；到期判定 `now >= last_rotated_at + interval` |
| `domains.jwt.grace_days` / `admin_jwt.grace_days` | `30` | 旧 current 保留天数（宽限）；≥ 0；省略宽限字段时默认 30 天 |
| `domains.llm_broker.grace_minutes` | `票 TTL + 5 分钟余量`（默认 70） | `llm_broker` 旧 current 保留分钟数（宽限）；≥ 0；省略宽限字段时由 `src/kernel/llm_ticket_ttl.py` 按 `RUNTIME_TASK_TIMEOUT + 300s` 票 TTL 加 300s 余量推导。显式 `grace_seconds < 票 TTL` 时拒绝该域轮换并给出可操作错误（不再允许 60 分钟默认值在默认 3600s 任务超时下留下 5 分钟验签空窗） |

* `configs/security.example.json` 的示例默认值：`interval_days=30`、`jwt`/`admin_jwt` `grace_days=30`、
  `llm_broker` `grace_minutes=70`；开启自动轮换时把 `enabled=true` 并**显式声明 `mode`**。
* 宽限字段各域都可用 `grace_days` 或 `grace_minutes`：`jwt`/`admin_jwt` 优先 `grace_days`，
  `llm_broker` 优先 `grace_minutes`；显式写另一单位也生效；都不写时按上表域默认（30 天 / llm 票 TTL+余量）。

**密钥环权威存储（DB 真源）**：首次部署用
`python3 scripts/rotate_security_keys.py --import-db --config configs/security.json`
把整份配置加密写入 `grape_t_security_keyring`（`secenc1:` AES-GCM 密文，KEK=现有
`GRAPE_DB_ENCRYPTION_KEY`），之后所有节点以 DB 为唯一真源、无需 `security.json`；轮换只更新
DB 密文（不写本机配置、不生成 `.bak-key-rotation`/`.rotation.lock`；锁固定 `security-rotation:db`），
多主天然共享。无 DB 行/DB 不可用时保持旧 `security.json` 回退路径，兼容滚动升级与回滚；
无法解密 DB 行时 rotation 直接报错，缓存进程保留上次成功配置。重复导入相同内容幂等，内容不同
默认拒绝，显式 `--force` 才覆盖（防旧文件回滚新密钥）。稳态轮询默认 1s（`GRAPE_SECURITY_DB_RELOAD_SECONDS`
可调大）且密文未变不重复解密。
* 字段类型/取值非法（非布尔、非数字、负数、`interval_days`/`check_interval_minutes` 为 0、`mode` 非枚举、
  `propagation_seconds` 为负等）会被拒绝：自动轮换/CLI 报错且**不写文件**；单轮调度失败只记 WARNING，
  下一轮重试。`enabled=false` 时自动轮换全跳过（即使 mode 非法）；但手动 `--rotate`/`--prune` 在 mode
  非法时仍报错。
* 宽限要覆盖旧凭据的在途寿命：
  * `jwt` / `admin_jwt`：access 15 分钟；refresh 滚动 7 天（绝对上限 30 天）。默认 30 天覆盖。
  * `llm_broker`：`tkh1` 票 TTL ≤ `RUNTIME_TASK_TIMEOUT + 300s`（`ctr1` 控制面票 30s；默认 3600s 任务超时 → 3900s）。省略宽限字段时默认宽限 = 票 TTL + 300s 余量（默认 4200s = 70 分钟）；显式配置的宽限 `< 票 TTL` 时该域轮换直接拒绝报错（`grace_ttl_error`，见 `--status`/域状态），需把 `grace_minutes` 调到 ≥ `ceil(票 TTL/60)` 或同步调整 `RUNTIME_TASK_TIMEOUT`。`grace=0` 仅在没有在途票/明确接受失效窗口时使用。

### 2.2 运行态字段（组件维护，一般不要手改）

单机/原子轮换与基线/prune 写回同一域块：

```json
"jwt": {
  "secret_keys": "j...:<secret>,<旧kid>:<secret>",
  "kid_current": "j...",
  "last_rotated_at": "2026-01-31T00:00:00Z",
  "retire_after": { "<旧kid>": "2026-03-02T00:00:00Z" }
}
```

shared 两阶段在 stage 后、finalize 前还会出现 pending 字段：

```json
"pending_kid": "j...",
"pending_since": "2026-01-31T00:00:00Z",
"pending_old_kid": "j_cur"
```

* `last_rotated_at`：上一次**轮换**（或首次基线）的 UTC 时间，格式固定 `YYYY-MM-DDTHH:MM:SSZ`；
  下次到期 = `last_rotated_at + interval_days`。shared 模式写的是 **finalize 时间**。
* `retire_after`：`kid → 最早可移除的 UTC 时间`。轮换 finalize 时旧 current 记为
  `max(已有值, finalize_at + grace)`；`current` 即使出现在 `retire_after` 里也**不会被 prune**。
* `pending_kid` / `pending_since` / `pending_old_kid`：仅 shared 两阶段的窗口期存在；
  `pending_kid` 是已加入池但尚未切为 current 的新 kid，`pending_since` 是 stage 时间，
  `pending_old_kid` 是 stage 时的 current（用于 finalize 前检测 current 是否被改）。
  **不要手改 pending 字段**；单机/single_host 模式不会产生它们。
* 运行态字段会被下一轮自动轮换/`--rotate`/`--prune` 覆盖或推进；手工改时间只建议在演练/故障处置时使用
  （`--now` 更适合演练）。重部署若用模板覆盖 `security.json` 会**丢失 pending 与 last/retire 状态**，
  发布时需保留现有运行态字段（见 §7/§9）。

## 3. mode 与多实例安全边界

### 3.1 mode 语义

| `mode` | 适用拓扑 | 互斥机制 | 写流程 | 自动轮换 |
|---|---|---|---|---|
| `""`（未声明） | 单机手工/尚未决定拓扑 | 本机文件锁 | 手动 `--rotate`/`--prune` 按单机原子执行 | **不执行**（`--run-due` 报错退出 1；调度器告警不写） |
| `single_host` | 单机、单写者、单 mgmt（或同机共享文件且确认只有一个自动轮换写者） | 本机文件锁（POSIX `flock`） | 一次原子写完成基线/轮换/prune；不等待传播 | 可执行 |
| `shared` | 多实例/多主共享同一份 `security.json` | DB 分布式锁（`src/kernel/lock.py`）+ 本机文件锁 | leader → stage（写 pending）→ 等 `propagation_seconds` → finalize（切 current/prune） | 可执行（需 leader） |
| 其它字符串 | — | — | 手动操作报错 | **不执行**（`mode_valid=false`；`--run-due` 报错退出 1；调度器告警不写） |

* **所有实例的 `mode` 必须一致**；未声明 mode 的实例不会自动轮换，shared 实例会去抢 leader，混用会导致
  行为不一致甚至密钥分叉。
* 手动 `--rotate`/`--prune`：`mode=""` 或 `single_host` 按单机原子；`mode=shared` 先抢 leader 并走共享
  协议；`mode` 非法时报错且不写文件。
* 处于 pending 窗口期时**不要切换 mode/删 pending 字段**：pending 只能由 shared 的 finalize（自动或
  `--run-due`/`--rotate`）收口；改 mode/手工清字段会破坏两阶段一致性（见 §3.2）。若确实遗留了
  pending 并在单机原子轮换（`--rotate` / `single_host` 自动）时被清理，实现会同时把未生效的
  staged kid 从池中移除，不会产生孤儿密钥；但 `--status` 见 pending 时仍应先让 shared 完成收口。
* **`single_host` 不等待传播**：要求确实只有一个写者/一个 mgmt worker。默认 systemd 单元
  （`deploy/systemd/grape-server.service`）启动 `--workers 2`，两个 worker 都会跑调度器；文件锁能串行化
  写入，但新 kid 在另一个 worker 热加载（TTL ~1s）前可能短时验签失败（新 kid 方向 ≤ 约 1s；旧 kid 仍在
  池内可用于反向验证）。选 `single_host` 时请把 worker 设为 1，或改用 `shared` 并让传播窗口覆盖热加载
  （残余风险/演练见 §9）。

### 3.2 shared：leader 锁与两阶段

**leader 锁**：

* 抢锁入口：`src/kernel/lock.py` 的 `acquire_lock` / `release_lock`（DB 分布式锁，与其它分布式任务锁
  同存储；另加本机线程锁）。同一配置真实路径同时只允许一个 leader。
* 锁 key：`security-rotation:<sha256(realpath(abspath(config_path)))>`（不暴露路径本身）。**不同
  realpath（不同挂载/不同路径）会得到不同锁 key，等于各抢各的锁**。
* 锁 TTL：`max(120, int(propagation_seconds × 启用域数) + 60)` 秒；`启用域数` 为策略中 `domains.<域>.enabled=true` 的域数量（不检查该域是否已配置池，保守取上界）。
* 抢不到 / DB 不可用 / 异常：**fail-safe 跳过，不写配置**：
  * 自动轮换：域结果标 `leader_unavailable`，只告警，等下一轮/恢复后再试；
  * 手动 `--rotate`/`--prune`：返回 `skipped`（`leader_unavailable`），CLI 退出码 0；
  * `--dry-run`：不加锁、不等待、不写。
* **kernel port 未绑定不是 leader busy**：leader 锁经 kernel `pipeline` port 访问 DB；端口未绑定/
  装配不完整（`PortNotBound` 等）属于调用路径错误，**不按 leader 不可用静默跳过**：`_leader_lease` 抛
  `RotationError`；独立 CLI 在需要 leader 的非 dry-run 操作前调用
  `src.api.contracts_wiring.ensure_bound()`，绑定失败或端口仍未绑定 → 明确错误、CLI 退出 1、不写配置
  （见 §5）。mgmt 进程由启动路径完成装配，不经过 CLI 的 ensure_bound。
* **锁内 mode 变化中止**：锁内重读后发现 `key_rotation.mode` 相对加锁前发生变化（`single_host` →
  `shared`/非法/其它值）或自动轮换时 `enabled` 变化 → 抛 `RotationError` 并**不写配置**，提示重试（shared
  需先绑定 ports/获取 leader）；shared 的 stage 前与 finalize 前重读同样校验 mode/enabled，变化即中止。
  不要用旧分支在无 leader 的情况下写入。
* **跨机安全闸（远端后端提示，不阻断）**：leader 互斥依赖 `distributed_locks` 所在的共享 DB；当前
  DB backend 非 MySQL（如 SQLite 本地文件）时，多主机各自抢本机锁会各自成为 leader。`rotation_status`
  会返回 `shared_backend_warning`，`--status` 输出 `WARNING:` 行，调度器每进程告警一次；多主 4 台在
  共享配置/共享 MySQL 就绪前应保持 `key_rotation.enabled=false`。
* `mode=shared` 且 `propagation_seconds=0` 时等同于原子切换：仅当所有签发/验签方立即读取新配置才可用；
  真实执行（非 dry-run）会打一次性告警，建议保持默认 5 秒以上。
* leader 在整轮自动执行期间保持（跨所有域）；文件锁只在每次读-改-写时持有，传播等待期间释放文件锁。

**两阶段（每个域串行）**：

1. **stage**（写一次）：在 leader + 文件锁内重读配置；生成新 kid/secret；把新 kid:secret 追加到
   `secret_keys`；写 `pending_kid` / `pending_since`（= stage 时间）/ `pending_old_kid`（= 当前
   `kid_current`）。**不修改 `kid_current` / `last_rotated_at` / `retire_after`，不 prune**；写备份并释放
   文件锁。
2. **传播等待**：保持 leader，等待 `propagation_seconds`（让所有验签方从共享配置/热加载读到新池）。
3. **finalize**（再写一次）：持文件锁重读配置；校验 `pending_kid` 仍在池内、`kid_current` 不等于
   `pending_kid`、且（若存在 `pending_old_kid`）`kid_current == pending_old_kid`；校验通过后切
   `kid_current = pending_kid`、旧 current 记 `retire_after = max(已有值, finalize_at + grace)`、
   `last_rotated_at = finalize_at`、清 pending、prune 已到期旧 key；写备份并释放文件锁与 leader。
4. 多域按 `jwt` → `admin_jwt` → `llm_broker` 串行执行，每域各自等待 `propagation_seconds`，因此
   **leader 总持有时间 ≈ 启用域数 × propagation_seconds**（含读写开销）。leader 锁 TTL 按该等待
   放大（`max(120, int(propagation_seconds × 启用域数) + 60)`，额外 60s 覆盖读写/DB 抖动），
   所以多域不会因 TTL 未放大而中途失锁。仍需让 `propagation_seconds` 贴近真实传播时间：过大只会
   拉长一轮耗时；启用新域或调大 propagation 后下一轮按新策略重算 TTL。
5. **单域失败隔离**：某一域在 shared 自动轮换中报错（如 pending 非法、配置损坏）不会阻断后续域的
   本轮执行；全部域处理完后把各域错误合并上抛（CLI 非 0 / 调度器告警），失败域配置已做清理
   （pending 与 staged kid 移除），下一轮可重试。

**崩溃恢复与异常**：

* stage 落盘后进程崩溃/重启：pending 保留在配置里；下次运行（本轮/下一轮调度或 `--run-due`）：
  * pending 已到 `pending_since + propagation_seconds`（以当前运行时间为 `now`）→ 直接 finalize
    （`last_rotated_at = now`，旧 current `retire_after = now + grace`）；
  * 未到期 → 本轮跳过（返回 pending 状态），等下一次运行；
  * pending 字段不完整/`pending_kid` 不在池/`kid_current` 已被改/已是 pending_kid → **清 pending 并
    报错，不切换 current**（`run_due`/CLI 退出 1；调度器只告警，pending 已清，需人工排查后重跑）；
  * **孤儿 staged key 清理**：清 pending 时一并移除孤儿 key——`pending_kid` 与本次 `expected_kid` 中
    「在池内且非 current」者，同时清其 `retire_after`；current 永不删；不在池/无法识别的 kid 不猜测、
    不删。否则未登记 `retire_after` 的 staged key 可能永远不会被自动 prune。错误信息会列出已清理的
    孤儿 key。staged kid 从未用于签发，移除后不会留下永久有效的孤儿密钥；
  * finalize 前 pending 已消失/被外部删除 → 报错不切换（不清空其它配置；若本次 `expected_kid` 仍在池内
    且非 current，同样清理该孤儿 key）。
* 若 stage 与 finalize 之间 pending 被外部删除（或整份配置被覆盖）：finalize 校验失败 → 报错不切换。
* 不要在 pending 期间手工修改 `kid_current`、删除新 kid、改 `pending_*` 或切 `mode`。

### 3.3 多主部署（现网多 mgmt）注意

* 现网多主（例如 4 个 mgmt 实例）要开启自动轮换：**必须显式 `mode=shared`**，且**所有签发/验签方**
  （各 mgmt、worker、external LLM broker 数据面、Rust 数据面等）**共享同一份 `security.json`**
  （同一 realpath/同一挂载，内容一致，含密钥池与 `key_rotation` 策略）。
* **`mode` 只决定协议，不解决配置分发**：如果配置只在某台机器更新、其它机器的文件/缓存未同步，
  新 kid 在未更新方无法验签；若 realpath 不同则 leader 锁 key 不同、互斥失效；若多机各有一份配置，
  会直接造成密钥分叉。做不到共享同一份配置/无法保证传播时，**保持自动轮换关闭**
  （`enabled=false` 或 `mode=""`），用停写维护窗口 + 手动协调轮换。
* 共享盘/共享卷上依赖 `rename`/`fsync` 的原子写语义需要先验证（组件用临时文件 + `fsync` +
  `os.replace` + 目录 `fsync`）；NFS 等网络文件系统需实测 rename/durability 与缓存一致性。
* DB leader 依赖：DB 不可用或锁被占用时自动轮换**停摆**（只告警、不写、不回退单机），修复后下一轮
  继续；手动 `--rotate`/`--prune` 同样 fail-safe 跳过。
* 各机应有 NTP 对时（`last_rotated_at`/`retire_after`/pending 判定都基于时间）；否则到期判定、
  宽限清理与票过期边界不一致。
* 重部署/配置管理若用模板整份覆盖 `security.json`，会丢 pending/last/retire 状态；发布前合并/保留
  运行态字段，且所有机器一起更新同一内容。
* 共享盘上的 `.bak-key-rotation` / `.rotation.lock` 也位于配置目录；多机回滚要以“所有机器都回到同一
  旧配置副本”为准（见 §8）。

## 4. 自动轮换行为

### 4.1 调度器（Grape 内置，无需外部 cron）

* 启动位置：`src/api/main.py`（单进程模式，lifespan 内）与 `src/api/grape_server.py`（四进程布局的 mgmt
  进程，lifespan 内）；shutdown 时停止。**不需要**系统 cron/systemd timer；worker/event/insight 不启
  调度器。
* 每个启动调度器的 mgmt 进程一个后台单例线程（`security-key-rotation`，daemon）；启动后**先立即跑一轮
  检查**，之后按 `check_interval_minutes` 等待（可用 `GRAPE_SECURITY_ROTATION_POLL_SECONDS` 覆盖轮询
  秒数，最小 0.05s，主要用于测试/演练）。
* 单轮逻辑：读 `configs/security.json` → 解析 `key_rotation` 策略 → `enabled=false` 直接返回；
  `enabled=true` 但 `mode` 未声明/非法 → 记 WARNING 并返回（**不写配置**）；否则只处理「域
  `enabled=true` 且 `secret_keys` 已配置」的域，有可执行域时调用 `run_due_rotations()`；解析/写入异常
  只记 WARNING，下一轮重试，不退出线程。
* 运行时修改 `key_rotation` 策略会被下一轮读到（热加载）；注意已开启时调度线程可能正处在等待间隔中，
  最长等一个检查周期；要立即执行可用 CLI `--run-due`（或重启触发立即一轮）。
* 多个 mgmt 实例/多机：每个 mgmt 都会启动调度器；`single_host` 由本机文件锁串行，`shared` 由 DB leader
  锁选出每轮唯一执行者；抢不到 leader 的实例本轮跳过（只告警）；**建议按 §3 选择 mode**。

### 4.2 首轮：只写基线

* 若某域没有 `last_rotated_at`：本轮**不生成新 kid/secret**，只写 `last_rotated_at = now`（并顺带 prune
  已到期的旧 key，如存在）；`next_rotation_at = now + interval_days`。shared 模式也先走 leader
  （但不需要传播等待）。
* 因此首次开启不会立刻换钥；最早一轮到期轮换发生在基线后 `interval_days` 天。
* 基线写入也算一次配置变更：会写备份 `configs/security.json.bak-key-rotation` 并触发热加载。

### 4.3 到期轮换

`now >= last_rotated_at + interval_days` 时：

* `single_host`（或手动且 `mode=""`）：一次原子写完成——生成新 kid/secret → 加入池 → 切
  `kid_current` → 旧 current 记 `retire_after=max(已有值, now+grace)` → `last_rotated_at=now` →
  prune 已到期且非 current 的 key。
* `shared`：stage（追加新 kid/secret + pending；不动 current/last/retire、不 prune）→ 等
  `propagation_seconds` → finalize（切 current、记旧 current retire、写 last、清 pending、prune），
  详见 §3.2；多域串行等待。

共同规则：

1. 生成新 kid：`<域前缀><UTC 时间戳><随机 hex>`（`jwt` → `j`、`admin_jwt` → `aj`、`llm_broker` → `bk`；
   kid 在一个域内唯一，且避开池内/`retire_after`/pending 中已有 kid）；
2. 生成新 secret：`secrets.token_urlsafe(32)`（≥32 字符），并避开**所有**域池现有 secret 与 env
   `JWT_SECRET` / `ADMIN_JWT_SECRET` / `GRAPE_LLM_TOKEN_SECRET` 的现值（按值去重，避免复用 JWT 密钥）；
3. 旧 current 留在池内到宽限结束继续验签；宽限到期并 prune 后旧 token/旧票失效；
4. 自动轮换只改 `configs/security.json` 里对应域块；不会修改 env，也不会改 `credential_keys`。

* `jwt` 验签按 token 的 `kid` 查池；`admin_jwt` 同（无 `kid` 的旧 env token 走既有兼容路径）；
  `llm_broker` 的 `tkh1`/`ctr1` 票不含 kid，验签依次尝试池内全部密钥，所以旧 key 只要还在池内，旧票就
  仍可验。

### 4.4 prune 语义

* 只删除同时满足「`kid` 在 `retire_after` 中」「`retire_after[kid] <= now`」「`kid != kid_current`」的 key，
  并同步移除其 `retire_after` 条目。
* **current 永不删除**（即使 `retire_after[current]` 已到期）。
* 没有 `retire_after` 条目的历史 key **不会**被自动删除（例如手工加入但从未轮换过的旧 key）；需要时用
  `--prune` 也不会删它——请人工确认后从 `secret_keys` 移除。
* 没有到期 key 时 prune 是 no-op：不写文件、不写备份、不建锁文件。

## 5. CLI（手动操作与演练）

```bash
python scripts/rotate_security_keys.py --status [--json]
python scripts/rotate_security_keys.py --rotate [DOMAIN] [--dry-run]
python scripts/rotate_security_keys.py --prune [DOMAIN] [--dry-run]
python scripts/rotate_security_keys.py --run-due [--dry-run]
# 通用可选：
#   --now <ISO UTC（如 2026-01-31T00:00:00Z）| epoch 秒>   固定当前时间（演练/对账）
#   --config <security.json 路径>                          临时/离线路径（默认 configs/security.json）
```

* `DOMAIN` ∈ `jwt` / `admin_jwt` / `llm_broker`；`--rotate`/`--prune` 省略 DOMAIN 时作用于全部域
  （未配池的域跳过）。动作必须四选一：`--status` / `--rotate` / `--prune` / `--run-due`。
* 退出码：`0` 成功（含 no-op / **leader 忙、DB 锁异常等 fail-safe skipped** / dry-run）；`1` 轮换、配置、
  依赖或写入错误（含 `--run-due` 在 `enabled=true` 但 mode 未声明/非法、`--rotate`/`--prune` 在 mode
  非法、`--rotate` 目标域无池、**`--rotate` 通配全部域均无池/缺配置**、非法 `security.json`、**CLI
  kernel ports 装配失败或 PortNotBound**、文件锁获取失败/属主无法保留、锁内 mode 变化、pending
  非法）；`2` 参数错误（缺少动作、**未知域**、非法 `--now` 等）。`--json` 下失败输出
  `{"ok": false, "error": "...", "exit_code": N}`；输出与状态里**永不包含 secret 值**。
* **CLI 依赖与绑定**：所有 CLI 动作（含只读 `--status`/`--preflight`/`--dry-run` 与 `--import-db`）
  因密钥环存储统一经 `MgmtService` 契约访问，都先在独立 CLI 进程内调用
  `src.api.contracts_wiring.ensure_bound()` 绑定 kernel ports；绑定失败或端口仍未绑定（`PortNotBound`
  等）→ 明确错误并**退出 1**，不会静默回退文件版配置。shared 写操作在绑定后再抢 leader；
  leader 忙/DB 锁异常（非端口装配错误）仍 fail-safe 跳过、退出 0。`--status`/`--dry-run`/无待办
  no-op（如 shared `--prune` 无到期 key）即使已绑定 ports 也**不抢 leader、不写配置、不建锁文件**。
  需要完整依赖（可导入 contracts_wiring/DB 驱动）且目标 DB 已初始化（分布式锁表可用）与共享配置可读。
* `--status`：只读快照，不写配置、不抢 DB leader、不泄露 secret（执行前仍先绑定 kernel ports 以读取
  DB 密钥环）。顶层给出 `enabled`、
  `mode`、`mode_valid`、`mode_error`、`armed`（enabled + mode 合法且显式）、`propagation_seconds`、
  `warnings`（如 llm_broker 宽限小于当前票 TTL）、`pending_kid`/`pending_since`（仅单域 pending 时）、
  `pending`（`{域: {kid, since}}`）、`leader_lock`（shared 时为 `{required:true,key,ttl}`，否则
  `null`）、`shared_backend_warning`（shared 且 DB backend 非 MySQL 时的跨机风险提示，否则空串）、
  `check_interval_minutes`、`domains`。每个域给出 `state`（`disabled` / `unconfigured` / `baseline` /
  `due` / `not_due` / `invalid`）、`armed`、`enabled`、`configured`、`env_fallback`、`kid_current`、
  `last_rotated_at`、`next_rotation_at`、`due`、`retirable`、`retire_after`、`pending`/`pending_kid`/
  `pending_since`/`pending_old_kid`/`pending_error`、`interval_days`、`grace_*`、`grace_ttl_error`、`error`
  等。CLI 人类输出会打印 `mode`/`armed`/`propagation_seconds`/`mode_error`/`leader_lock`、
  `shared_backend_warning`、`warning: ...` 与每域 pending 信息。
* `--run-due`：与调度器单轮等价：
  * `enabled=false` → 全跳过（`global_disabled`），退出码 0（即使 mode 未声明/非法）；
  * `enabled=true` 且 mode 未声明/非法 → 报错、不写、退出码 1；
  * 合法 mode 下只处理域 `enabled=true` 且已配池的域；首轮写基线、到期轮换 + prune；shared 有到期/
    基线/pending/prune 待办时绑定 ports 后再抢 leader（绑定失败 → 退出 1；leader 忙/DB 锁异常 →
    `leader_unavailable` fail-safe 跳过、退出 0）；无待办时不抢 leader；
  * `--dry-run` 不写配置/备份、不加锁、不等待（shared 在内存里规划 stage→finalize 并输出
    `staged`/`finalized`；执行前仍先绑定 ports）。
* `--rotate`：**手动立即轮换**；不看 `key_rotation.enabled`/域开关（显式运维动作），但要求目标域已配
  config 池（env 回退域报错，不会自动转池）；mode 非法时报错；`mode=""` 或 `single_host` 按单机原子
  执行（**不自动 prune**，旧 current 只记 `retire_after`）；`mode=shared` 先校验目标池，再绑定 ports
  并抢 leader（绑定失败 → 退出 1；leader 忙/DB 锁异常 → skipped、退出 0），执行 stage → 等
  `propagation_seconds` → finalize（finalize 内会 prune 到期旧 key）；若已有 pending：到期则直接
  finalize，未到期则返回 pending（不会另起一次轮换）。通配 `--rotate`（省略 DOMAIN）先统一校验：mode
  非法、`security.json` 缺失、任一块配置错误、或**全部域都未配池** → 报错退出 1（不会静默全 skip；部分域
  未配池仍跳过并标 `pool_not_configured`）；仅未知域为
  参数错误退出 2。手动轮换把 `last_rotated_at` 写为轮换/finalize 时间（自动轮换的到期计时从这次手动
  轮换重新起算）。
* `--prune`：手动清理到期且非 current 的 key；不看 `enabled`；mode 非法时报错；shared 仅在有到期 key
  或 pending 错误时才绑定 ports/抢 leader（无到期 key 的 no-op 不抢 leader、不建锁文件；leader 忙 → skipped、
  退出 0）；无到期 key 时 no-op。
* `--dry-run`：只计算并输出计划，不写配置、不写备份、不加锁、不等待；shared 也不会真的 sleep。
  `--now` 只影响本次计划/写入时间（写 `last_rotated_at`/`retire_after`/`pending_since` 用该时间；
  shared 真实执行且本轮需要 stage 时仍会等待 `propagation_seconds`，最终 `last_rotated_at =
  now+propagation`；pending 恢复直接 finalize 则用 `now`），不会改系统时钟。
* `--config`：用于临时文件/离线演练（例如生成到待审路径后再替换）；**写后 `reload()` 重载的是进程默认
  `configs/security.json`**，不是 `--config` 指向的文件；leader 锁 key 也按该路径 realpath 计算，离线
  文件不会与生产配置互斥。要让运行进程生效，需把结果放到默认路径（或共享配置）再让进程读取。
* 输出/结果字段：`--rotate`/`--prune` 返回 `mode`、`propagation_seconds`、`leader`/`leader_required`/
  `leader_acquired`、`staged`/`finalized`、`pending` 等；`--run-due` 另含 `staged`/`finalized`/
  `pending`/`leader` 等顶层字段（`staged`/`finalized` 为域列表，`pending` 为 `{域: {kid, since}}`）。

示例：

```bash
# 查看状态（不写、不加锁、不泄露）
python scripts/rotate_security_keys.py --status
# 演练：手动轮换 admin_jwt 会做什么（不写文件；shared 下不等待）
python scripts/rotate_security_keys.py --rotate admin_jwt --dry-run
# 按策略执行到期轮换（enabled=true 但 mode 未声明/非法会退出 1；dry-run 只出计划）
python scripts/rotate_security_keys.py --run-due --dry-run --now 2026-01-31T00:00:00Z
# 手动清理已过宽限的旧 key（不删 current）
python scripts/rotate_security_keys.py --prune jwt
```

## 6. 写入、备份、锁与热加载

### 6.1 原子写、备份、锁与权限

* 写入流程（同目录文件锁内）：重读配置 → 校验策略与待写域（`secret_keys`/`kid_current`/`retire_after`/
  `last_rotated_at`/pending 可解析）→ 校验锁内 `mode`/`enabled` 未被并发修改 → 写备份 → 临时文件 +
  `fsync` + 恢复属主/权限 + `os.replace` + 目录 `fsync` → 调用 `security_config.reload()`。写入失败/备份
  失败不覆盖原文件；`reload()` 失败不回滚已落盘配置，只在结果里带 `reload_error` 告警（其它进程仍会在
  热加载时读到新配置）。
* **文件锁 fail-closed**：`<security.json>.rotation.lock`（同目录，可能保留）；POSIX 上用
  `os.open` + `fcntl.flock` 做跨进程互斥。**打开锁文件或 flock 失败 → 抛 `RotationError`、拒绝无锁写入**
  （不再吞错继续）；只有平台没有 `fcntl`（如 Windows）才回退进程内锁并打 WARNING（跨进程互斥不可用）。
  **本地文件锁只保证单机互斥**；跨实例互斥由 shared 的 DB leader 锁承担（§3.2）。
* **锁内 mode/enabled 变化中止**：single_host 的 `--run-due`/`--rotate`/`--prune` 在文件锁内重读后校验
  `mode`；若变为 `shared`/非法/其它值，或自动轮换时 `enabled` 变化 → 抛 `RotationError`、"请重试"、**不写
  配置**；shared 的 stage 前/finalize 前重读同样校验（§3.2）。避免按旧分支在无 leader 的情况下写入。
* **属主保留**：原子写保留目标 `security.json` 的原 uid/gid（临时文件先 `chown` 到原属主再 replace）。
  root 跑 CLI 不会把目标改成 root；非 root 且无法 chown（EPERM 等）→ **fail-closed 拒绝替换**；平台/
  文件系统不支持 chown（Windows 或 ENOSYS/EINVAL/ENOTSUP/EOPNOTSUPP）才跳过并告警。NFS root-squash/
  无法 chown 的环境需先确认或改用与目标同 UID 的账号执行 CLI。已有备份同样保留原属主；**新建备份由
  运行用户创建**，建议以服务 UID 运行 CLI（或预置备份属主），避免备份属主与配置不一致。
* 备份：`<security.json>.bak-key-rotation`，内容为**本次写入前的整份配置**（含旧 secret），权限 0600；
  **每次写覆盖**（只保留最近一次）。shared 两阶段各写一次（stage、finalize），最终备份是最后一次写入前
  的状态（stage 后/finalize 前的配置，含 pending；多域时包含前面域已 finalize 的结果）。需要长期回滚点
  请自行在变更前另存；备份含密钥，按敏感文件保护。
* 文件权限：写回保留原 `security.json` 的权限位；新文件/备份默认 0600。`configs/security.json` 含全部
  密钥，部署时应保持 0600 且不入版本库。
* 状态持久化：`last_rotated_at` / `retire_after` / pending 都写在 `security.json` 同域块；重部署/配置管理
  若整份覆盖会丢失这些运行态（§7/§9）。
* 原子写避免读请求看到半截 JSON；手工编辑 `security.json` 也建议用临时文件 + rename 原子替换（非法
  JSON 的后果见 §6.2）。

### 6.2 热加载机制

* `security_config._load()` 带进程内缓存 + 文件指纹 + **last-known-good**：TTL `_RELOAD_CHECK_SECONDS = 1s`；
  超过 TTL 后比对文件签名 `(exists, mtime_ns, size, ino)`，创建/修改/删除都会触发重读；成功才替换缓存并
  清空池解析缓存。因此**文件变化后，进程下一次读取安全配置时（约 1 秒内）自动生效**——不是后台线程
  推送，也不需要调用 `reload()`。
* **last-known-good**：已成功加载过配置时，若 security.json 读取/解析失败、文件缺失、stat 失败、顶层
  非 JSON 对象、或已知字段类型错误（`env`、`jwt`/`admin_jwt`/`llm_broker` 块及 `secret_keys`/
  `kid_current`、`credential_keys`/`credential_kdf_salt`）→ **保留上次成功配置并告警**（同一路径/原因
  60s 节流），不清空、不降级生产判据；文件恢复/修好后自动重读。`get_env()` 对类型异常安全处理（非字符串
  按空值/development）。
* `security_config.reload()`：强制忽略缓存/TTL 重读，**只有读取/校验成功才替换配置**；失败保留
  last-known-good 并告警。`reload_if_changed()`：忽略 TTL 立即检查，检测到文件状态变化（创建/修改/删除/
  路径切换/首次加载）返回 `True` 并尝试重载；失败同样保留 last-known-good；未变化/外部注入返回 `False`。
  测试/代码直接注入 `_config` 时不会触发文件重载。
* **首次启动没有 last-known-good 时的边界**：文件缺失 → 按空配置（development/开发测试兜底）；首次读取/
  解析失败 → 返回 `{}` 且不缓存（下次重试），**不会**假装生产。生产判据不能只依赖 `security.json` 的
  `env=production`：请同时用 `GRAPE_HOST_ENV=production`（或等价 prod 主机标记）和/或 prod DB/DSN 标记
  兜底，否则启动时正好遇到配置缺失/坏 JSON 可能按开发/测试运行；`is_production()` 之外，凭据/用户 JWT
  等生产判据已叠加 DB/主机标记（见 §6.3）。加固后仍建议原子写 + 监控告警，避免长期依赖 last-good。
* 自动轮换写入后主动调用 `reload()`；其它进程（同机或共享同一文件）靠 TTL 自动感知。shared 模式的
  `propagation_seconds` 就是给这段时间留余量；**传播期间的新池必须能被所有验签方读到**。

### 6.3 热加载覆盖范围

| 配置 | 是否热加载 | 生效方式 / 备注 |
|---|---|---|
| `jwt.secret_keys` / `jwt.kid_current` | ✅ | `jwt_utils` 每次签发/验签按当前配置值刷新池快照；新签发用新 `kid_current`，旧 kid 在池内仍可验；**池配置非法时签发 fail-closed**（见下） |
| `admin_jwt.secret_keys` / `kid_current` | ✅ | 管理端池按 raw 值缓存失效；签发带新 `kid`、验签按 kid 查池 |
| `llm_broker.secret_keys` / `kid_current` | ✅ | 票据 HMAC 材料按 raw 值缓存失效；`tkh1`/`ctr1` 验签 try-all |
| `key_rotation` 策略（含 `mode`/`propagation_seconds`/开关） | ✅ | 调度器每轮读取；CLI 每次执行读取；改 `mode` 的注意事项见 §7 |
| `env`（如 `production`/`development`） | ✅ 读取 | 字段读取本身热生效；**启动门禁不会重跑**（见下） |
| `credential_kdf_salt` | ⚠️ 值可读，但受 latch/数据约束 | 仅派生路径使用；运行进程的凭据密钥环受 `credential_crypto` latch 约束，变更需重启；写出 `hkdf2-` 信封后变更会使旧信封不可解（属数据重封场景） |
| `credential_keys` | ❌ | `credential_crypto` 进程内 latch，不随热加载更新；变更/首次配置需重启 + 重封存量 |
| env 变量（`JWT_SECRET`、`ADMIN_JWT_SECRET`、`GRAPE_LLM_TOKEN_SECRET`、`GRAPE_FORBID_DERIVED_CREDENTIAL_READ` 等） | ❌ | `JWT_SECRET` 在导入期读取；其它 env 也按进程环境管理；改 env 需重启/重新部署 |
| 启动门禁 / `startup_audit` / 盐 pin | ❌ | 只在进程启动时执行；热改 `env=production`、凭据密钥或池不会重新跑门禁；确认生产配置后应重启复验 |

**用户 JWT 池运行/热加载行为**（与 `admin_jwt` 同口径，Round9 已补齐无池与短密钥验签）：

* **生产判据** = `is_production()`（`security.json env=production`）**或** DB/主机 prod 标记
  （`dev_envelope_forbidden_reasons()`：`GRAPE_HOST_ENV`/DSN/库名/主机等；见凭据文档的启动门禁/生产判据
  清单）。命中生产判据且**无 `jwt` 池**：`validate_jwt_secret()` 为 False；`_get_signing_secret()` 抛 `RuntimeError`
  （"生产判据命中…无池时不得回退 JWT_SECRET 或开发随机密钥"），**即使 `JWT_SECRET` 很强也不放行**；
  mgmt 启动门禁/生产判据要求显式配置池。非生产且无池：强 `JWT_SECRET` 回退、开发/测试随机兜底保持兼容。
* 配置池非空时：池语法、`kid_current` 缺失/不在池、任一 secret <32、只有 `kid_current` 无池 → 记录明确
  错误（如 `jwt.kid_current 不在 jwt.secret_keys 中`）；`validate_jwt_secret()` False；
  `_get_signing_secret()` 抛 `RuntimeError`，绝不回退 env/随机。
* **验签**：池内 kid 的 secret ≥32 才可验签；**<32 的 kid 即使被 `kid_current` 命中或出现在 token 的
  `kid` 中，验签也直接拒绝**；≥32 的旧 kid 在池内仍可验旧 token。池语法错误导致池不可解析时旧 kid 也
  无法验签；`kid_current` 写错/缺失但池语法合法时，旧 kid 验签仍保留。**无 `kid` 旧 token 仍回退强
  env `JWT_SECRET`**（生产判据下不再用开发随机兜底），但生产判据下不能据此签发。
* 运行中热加载到坏配置：下一次签发即 fail-closed；last-known-good 适用于整个 `security.json` 读取失败
  （坏 JSON/缺失/字段类型错 → 保留旧配置，不触发上述池错误）；配置合法但业务内容错误（如
  `kid_current` 写错、短 secret）仍按上述规则 fail-closed。
* 启动门禁在 mgmt（`main.py`/`grape_server.py`）无条件检查：一旦 `jwt` 池配置错误，**任何环境**
  （含开发/测试）都会拒绝启动并输出 `JWT 密钥池配置错误：...`；`admin_jwt` 与凭据密钥等其余检查按
  生产判据执行。非 mgmt 进程不跑启动门禁（见 §9）。

**管理端运行时材料校验（Round9 补齐）**：

* 生产判据下签发、验签与热加载复用 `admin_jwt_startup_error()` 同一实现（`admin_jwt_config_error`）：
  - `admin_jwt` 池非空：语法、`kid_current` 命中、每 secret ≥32，且**每个池 secret 不得等于 env
    `JWT_SECRET` 或 `jwt.secret_keys` 任一 secret**（否则签发抛 `RuntimeError`、验签拒绝，不回退 dev）；
  - env `ADMIN_JWT_SECRET` **即使池已配置**也校验 ≥32 且不得复用 `JWT_SECRET`/`jwt.secret_keys`；
  - 生产判据且池/env 都未配置：签发报错、无 kid 旧 token 验签拒绝（不回退 dev 域分离哈希）。
* **热改池为复用材料**（如 `admin_jwt.secret_keys = "a1:<JWT_SECRET>"`）后：下一次签发抛错；旧/伪造
  admin token 验签拒绝（不会返回 dev 或复用密钥）。开发态（非生产判据）无池/env 时仍保留 dev 域分离
  回退；池/env 已配置时的材料独立性在开发态同样校验。
* 缓存：池解析按池原文、签发校验按 `(池原文, kid_current)`、env 回退按 env 原值、运行时材料校验按
  `(池原文, kid_current, ADMIN_JWT_SECRET, JWT_SECRET, jwt 池原文, 生产判据)` 缓存；任一原始输入变化即
  重算（热加载改池/改 env 不会命中旧校验）；`--status`/启动日志不打印 secret。

* `JWT_SECRET` 轮换仍是“换 env + 重启”，重启后全部 token 失效（与自动轮换的 config 池相互独立）。
* 需要重启的场景：改 env、改 `credential_keys`（并做 011 类重封）、要让启动门禁重新评估、进程启动时
  的其它一次性校验。其余池/策略变更可直接依赖热加载；但**切换 `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`
  也属于 env 变更，需重启**（见 `docs/security/credential-key-separation.md`）。
* `security_rotation` 的调度轮询间隔（`check_interval_minutes`）也在每轮读取；若在同一轮等待中改了
  `enabled`/`mode`，最长等一个检查周期才自动执行；`--run-due` 可立即执行。
* **不要在 pending 未完成时改 `mode`**：pending 只能由 shared 收口；改成 `single_host`/`""` 可能让
  pending 长期悬挂，改 mode 前先 `--status` 确认无 pending（或让 shared 完成 finalize）。

## 7. 多机/多实例注意事项

* 自动轮换只改**本机/共享文件**的 `configs/security.json`；**不会**自动把配置分发到其它主机/容器/外部
  数据面。
* 所有签发/验签进程（含 external LLM broker 数据面、Rust 数据面、各 worker 机型）必须看到**同一份密钥
  集合**，且轮换时先让新 key 到达所有验签方，再切 `kid_current`；shared 的两阶段正是为此设计：
  `propagation_seconds` 内所有验签方必须能读到新池。
* 多主场景（如多个 mgmt 实例）必须显式 `mode=shared`，且**同一份 `security.json` 的同一 realpath/
  挂载**；仅配置 mode 不解决分发；各机配置不同/路径不同会导致互斥失效与密钥分叉。无法共享配置时，
  保持自动轮换关闭，改用停写维护窗口 + 手动协调轮换。
* **多主 4 台部署的硬要求**：在“共享同一份 security.json + 共享同一个 MySQL 库（distributed_locks）”
  两者都就绪前，4 台都保持 `key_rotation.enabled=false`（或 `mode=""`）。`mode=shared` 只声明协议，
  不会校验文件是否真的共享；`--status` 的 `shared_backend_warning` 只能提示 DB 非 MySQL 的风险，
  配置是否共享仍需发布侧保证。
* `single_host` 同机多进程（多 worker/多进程共读同文件）：原子切换后其它进程依赖约 1 秒热加载
  TTL 才能看到新 kid，期间用新 kid 签发的 token 可能短暂无法被旧配置进程验签；反方向（旧 kid）
  因宽限保留在池中仍可验。多进程同机建议使用 `shared` 两阶段，或确认进程能即时读取配置。
* 文件锁只保证单机互斥；跨实例互斥由 shared 的 DB leader 锁承担；不要依赖 NFS/共享卷上的 `flock`
  做全局互斥。多机应选主/单写者，或只在共享同一文件的实例上使用 shared。
* 轮换与宽限/prune 都基于本机时间：各机应有 NTP 对时，否则到期判定、宽限清理与票过期边界可能不一致。
* 备份/锁文件都在配置同目录，多机各自本地产生（共享目录则共享）；跨机回滚以“发布到所有机器的旧配置
  副本”为准；共享盘 rename/fsync 语义需验证（见 §3.3）。
* `GRAPE_SECURITY_ROTATION_POLL_SECONDS` 只影响本机调度轮询；不代表跨机同步。
* 外部数据面（external/Rust）如果不能在 `propagation_seconds` 内读取到新池，则**不要开启自动轮换**，
  或先实现/验证其重载能力；`mode=shared` 只是协调协议，不会替它更新配置。

## 8. 开启、演练、回滚与停用

**开启前**：

1. 明确拓扑：单机单 mgmt → `single_host`；多主/多实例 → `shared`，且确认所有签发/验签方共享同一份
   `security.json`（同一 realpath/挂载）并能在 `propagation_seconds` 内读到更新；做不到就保持关闭。
2. 确认要自动轮换的域已配置 config 池（env 回退域不会被自动转池）；核对 `interval_days` / `grace_*`
   （`jwt`/`admin_jwt` 覆盖 refresh；`llm_broker` 省略时默认按票 TTL+300s 余量推导（默认 70 分钟），显式宽限 < 票 TTL 拒绝该域轮换；调大 `RUNTIME_TASK_TIMEOUT` 后默认值随之放大）；选择 `mode`、`propagation_seconds`、
   `check_interval_minutes`；所有实例的 `mode` 保持一致。
3. 先把 `configs/security.json` 另存一份（`.bak-key-rotation` 只有最近一次；shared 两阶段会各写一次，
   最终备份是 finalize 前的 stage 状态，见 §6/§9）。
4. 对照 §9 检查启动门禁范围、逐进程配置一致、leader/DB、NTP、共享盘语义、pending 保留策略、**待完成
   证据项（B-01/B-02/C-05）** 与属主/锁权限；`shared` 未完成真实环境演练前不得在生产开启（C-05）。

**开启（示例）**：在 `configs/security.json` 设 `key_rotation.mode`（`single_host` 或 `shared`）、
`key_rotation.enabled=true`，并把目标域 `domains.<域>.enabled=true`；`enabled=false` 时任何自动轮换
都不会发生。策略热加载后调度器下一轮生效；也可先 `--run-due --dry-run` 看计划，再 `--run-due` 立即执行
（首轮只写基线）；shared 真实执行会等待 `propagation_seconds`。

**演练**：

- **先测试环境，禁止直接生产试跑**：先用 MySQL 测试环境完整演练（推荐预发用生产库备份恢复到隔离实例），
  再按 `docs/security/credential-key-separation.md` §3.1.1 的顺序演练；DB 真源模式下轮换只写 DB，
  测试环境要覆盖 `--preflight`、DB 轮换两阶段/leader 锁、错误 KEK/密文 fail-closed。
- **生产切换**：测试/预发演练通过且记录 go/no-go 证据后，生产先停写/快照，再执行 `--run-due --dry-run`
  或手工 `--status --json` 核对，确认后再执行真实轮换；不要在生产直接试跑写操作。

```bash
python scripts/rotate_security_keys.py --status --json
python scripts/rotate_security_keys.py --preflight --json
python scripts/rotate_security_keys.py --run-due --dry-run --now 2026-01-31T00:00:00Z
```

**回滚**：

* 单机：可把 `configs/security.json.bak-key-rotation`（或变更前副本）原子替换回
  `configs/security.json`；注意旧 key 在宽限期内仍应保留在池中。
* shared：finalize 成功后 `.bak-key-rotation` 是 **stage 后、finalize 前**的配置（含 pending）；把它
  直接回滚会让下次运行按 pending 继续 finalize。要真正回滚到轮换前，请使用变更前另存的副本，并确保
  所有机器同步回滚同一份；若希望保留新 kid 的 token/票据，回滚前把新 kid 留在池中。
* 回滚会移除新 kid：已用新 kid 签发的 token/票据将无法验签（需保留新 kid 或接受重登/重试）。
* 不要在 pending 未收口时回滚/切换 mode；先确认 `--status` 无 pending，或按 shared 流程 finalize。
* 不要把备份长期留在可被低权限读取的位置（备份含旧 secret，权限 0600）。

**停用**：把 `key_rotation.enabled` 或对应域 `enabled` 置 `false`；自动调度停止，手工 `--rotate`/
`--prune` 仍可用（它们不看自动开关，但 mode 非法仍报错、shared 仍需 leader）。若关闭时存在 pending，
它不会自动消失：保持 `mode=shared` 并用 `--run-due`（需 enabled=true）/`--rotate` 触发 finalize，或按
上述回滚方案处理，不要直接切 mode/删字段。

## 9. 上线前核对清单（含启动门禁范围）

**启动门禁范围（评审 #6）**：

* 启动门禁只在 mgmt 进程运行：`src/api/main.py`（单进程）与 `src/api/grape_server.py`（四进程 mgmt）。
  生产判据下检查 JWT 池/强密钥、管理端密钥、`credential_keys`、邮件、Cookie、OAuth 等；用户 JWT 池
  配置非法时**任何环境**都会阻止 mgmt 启动。
* runtime（`grape_worker_server`）、event（`grape_event_server`）、insight（`grape_insight_server`）**不跑**
  启动门禁：`credential_keys` 缺失/不一致在首次读写凭据信封时失败（`/env`、claim、任务快照加密等）；
  insight 不直接读写凭据信封；JWT 池非法在这些进程里会在首次签发/验签时 fail-closed。不要依赖启动
  日志发现这些进程的配置问题。
* 上线前逐进程核对（mgmt / runtime / event / insight / external 数据面 / 各 worker 机型）：
  * `configs/security.json` 内容一致：`env`、`jwt` / `admin_jwt` / `llm_broker` 池与 `kid_current`、
    `key_rotation`（`enabled`/`mode`/`propagation_seconds`/域开关/宽限）、`credential_keys`/
    `credential_kdf_salt`、运行态 `last_rotated_at`/`retire_after`/pending；
  * env 一致：`JWT_SECRET`、`ADMIN_JWT_SECRET`、`GRAPE_LLM_TOKEN_SECRET`、
    `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`、数据库/主机判据相关变量；
  * shared 模式下所有实例看到的 `security.json` 是同一 realpath/挂载内容一致；旧版本/旧副本已清理。

**轮换相关**：

* `mode` 已显式且所有实例一致；多主场景使用 `shared` 且共享同一份配置；否则保持自动关闭。
  选 `single_host` 时确认只有一个自动轮换写者/单 mgmt worker（默认 systemd `--workers 2` 不满足，见 §3.1）。
* `--status` 显示期望的 `mode`/`armed`/`enabled`/`leader_lock`/`warnings`；`--run-due --dry-run` 计划符合
  预期；`--run-due`（enabled 且 mode 未声明/非法）应按预期拒绝；`--rotate` 通配全部域无池/缺配置/非法
  mode 应退出 1；`--prune` shared 无到期 key 应为 no-op（不抢 leader、不建锁）。CLI 任一动作缺少端口装配/
  `PortNotBound` 都应退出 1，不得静默回退文件配置。
* `llm_broker` 宽限 ≥ 当前 `RUNTIME_TASK_TIMEOUT+300s`（默认 65 分钟票 TTL / 默认按 TTL+余量推导 70 分钟 grace；显式小于票 TTL 拒绝轮换）；
  `--status` 的 `warnings` 为空；调大任务超时后已同步调大 grace。
* shared：DB leader 可用；**独立 CLI 任一动作都需绑定 kernel ports**（`contracts_wiring.ensure_bound()`，
  端口/DB 依赖齐备）；`propagation_seconds` 覆盖所有验签方（含 external/Rust）的加载/缓存；各机 NTP；共享盘
  rename/fsync 已实测；多域总等待由 leader TTL 按启用域数覆盖（见 §3.2）；leader 忙/DB 锁异常时 fail-safe
  跳过（exit 0），port 未绑定/装配失败应明确 exit 1（不得当作 leader busy）。
* 文件锁/属主：POSIX 锁打开/flock 失败应 fail-closed（无锁不写）；`security.json` 属主在轮换后保持不变
  （root 跑 CLI 也不改属主；无法 chown 时拒绝替换）；建议以服务 UID 运行 CLI，NFS root-squash/无法 chown
  环境先确认；已有备份属主保留、新备份按运行用户创建。
* 锁内/两阶段 mode 竞态：锁内 mode 变为 shared/非法或 enabled 变化应中止重试且不写；演练中注入验证。
* 重部署/配置管理不会覆盖掉 pending/last_rotated_at/retire_after；轮换前后 `configs/security.json`
  0600、备份按敏感文件保护。
* 已有 pending 时：先按 shared 完成 finalize 或回滚，确认无 pending 后再改 mode/停用；pending 非法/丢失
  时会清 pending 并清理孤儿 staged key（非 current），错误信息列出已清理 key。

**凭据迁移与派生读开关（配合 `docs/security/credential-key-separation.md`）**：

* 011 迁移：维护窗口内停写（至少停掉会落凭据信封的进程）；默认未登记表列扫描通过（0 命中或已登记并
  解释）；`--apply` 后复核与 dry-run 均干净；`--accept-unlisted`/`--no-scan-unlisted`/
  `--accept-undecodable` 都不能当作“与 `JWT_SECRET` 完全脱钩”的证明。
* `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`：011 清零前保持关闭（默认关）；按“发布代码（关）→ 011
  清零 → 逐台 canary 开启并重启 → 全量”的顺序推进；环外历史派生信封仍存在时开启会直接导致
  `UnknownKeyError`/凭据缺失；`dev` 环外本就不可解（需环内 `dev` 或 011 重封）；回滚方式是取消该 env
  并重启。

**待完成 / 上线前证据项（arch 审查 B-01/B-02/C-05；B-02 已完成代码埋点/规则，生产实测证据未关闭）**：

* **B-01（011 迁移回滚演练 + 生产规模测量）**：已补齐 `--rollback <BACKUP_TABLE>` 自动回滚（备份表
  `grape_t_rewrap_011_bak_<UTC>_<pid>` 含 `row_pk`，主键定位恢复；旧备份表无 row_pk 回退值匹配）及
  单元测试；隔离库优化前实测：runtime 39,799 条 agent_tasks/103 表/3000 信封 dry-run 143s、apply
  641s（根因：无索引逐条 `WHERE BINARY env_extra=旧密文` 全表扫描）、复核 145s 命中 0；mgmt 500 行
  9s、回滚 0.32s（退出码 3 为原有 7 条不可解）；insight 1000 行 dry-run 14s/apply 19s/回滚 4.34s。
  apply 已改为单列主键定位（`WHERE pk=? AND col=旧密文`），备份表记录 row_pk，但**优化后的 MySQL
  等规模 apply/rollback 耗时、锁等待/主从延迟、备份表体积仍需复测留档**；未完成前不得把 011 视为
  已具备生产级性能/回滚验收证据。
* **B-02（轮换可观测性四项）**：已接入 **Metrics**（`grape_security_rotation_runs_total` /
  `errors_total` / `duration_seconds` / `last_success_timestamp_seconds` /
  `keys_pruned_total` / `grape_security_keyring_writes_total`）、**Traces**（`feature_span`
  `security_rotation.rotate/prune/run_due`）、**Profile 标签**（`feature_profile` +
  `GRAPE_PYROSCOPE_ENDPOINT`）以及 `deploy/alerts.yml` 的 `GrapeSecurityRotationFailed` /
  `GrapeSecurityRotationStale` 规则；告警阈值与推导已写在规则注释中（失败 1h>0；
  未成功 40 天 = 30 天默认周期 + 10 天余量，属规则占位/推导值，生产实测基线待演练回填）。
  剩余待补的是生产阈值实测/告警演练记录；在此之前仍不应把「已埋点」当作「已完成生产告警验收」。
* **C-05（shared 真实 DB leader/共享盘/多实例演练）**：测试中的 leader 锁/传播等待以 fake/替换实现
  为主，覆盖协议与错误分支；**尚未**在目标 DB + 共享盘 + ≥2 mgmt 实例（最好跨主机）完成真实演练：
  leader 竞争/释放/过期、双实例同时 `--run-due`、stage→传播→finalize、finalize 前崩溃→pending 恢复、
  文件锁/共享盘 `rename`/`fsync`、NTP 偏差、其他实例热加载可见性、独立 CLI `ensure_bound` 绑定路径。
  **完成并留档（时间、实例数、故障注入、观察结果）前，生产不得开启 `shared`**；`--status`/单测通过
  不等于协议在真实环境已验收。
* **残余风险（M-03）**：`single_host` 不做传播等待，而默认 systemd 单元 `--workers 2` 会起两个 mgmt
  worker；两者同时跑调度器时，文件锁能串行写但新 kid 在另一 worker 热加载前（≤约 1s）可能短时 401。
  代码未强制拦截；请单 worker 或改用 `shared`（并把 `propagation_seconds` 调到覆盖热加载），并在上线
  清单中确认。

## 9.1 数值来源（B2 整改）

| 数值 | 值 | 来源/推导 | 状态 |
|---|---|---|---|
| `_GENERATE_RETRIES` | 64 | 数学推导：kid 32bit 随机后缀与现有池冲突概率约 N/2³²，64 次重试仅在 RNG 失效时耗尽 | 有来源 |
| `_DEFAULT_LOCK_TTL_SECONDS` | 60s | 覆盖单轮轮换+传播默认窗口（策略默认 60min 检查间隔、propagation 5s），崩溃后自动过期；见 §2 锁 TTL 公式 | 有来源 |
| `_RELOAD_CHECK_SECONDS` / `_DB_RELOAD_DEFAULT_SECONDS` | 1s | 对外契约「配置热加载约 1 秒内」；DB 轮询可由 `GRAPE_SECURITY_DB_RELOAD_SECONDS` 调 | 契约来源；集群读压上界 **INSUFFICIENT DATA TO VERIFY**（需生产测量） |
| `_LOAD_WARN_INTERVAL_SECONDS` | 60s | 故障持续期告警节流，避免刷屏；成功加载重置 | 有来源 |
| `TICKET_TTL_BUFFER_SECONDS` / `GRACE_EXTRA_MARGIN_SECONDS` | 300s | 沿用原 runtime 票据收尾缓冲；需任务看门狗收尾与 LLM 请求排干时序实测 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| Pyroscope `sample_rate` | 100 | 默认全采样；需高负载 mgmt 进程 CPU 开销/采样密度实测后调低 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `_DEFAULT_STOP_TIMEOUT_SECONDS` | 5s | 调度线程停止 join 上限，防进程退出卡死；DB/共享盘抖动下收尾耗时待实测 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `_SCHEDULER_MIN_SLEEP` | 0.05s | 环境变量极小时的防忙等下限；调度轮询抖动/DB 负载待测量 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| 轮换耗时直方图 buckets | 0.01~30s | 0.01/0.05/0.1/0.5/1/5/30s 为对数近似占位，需生产轮换耗时分布实测校准 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `_MATERIAL_CACHE_MAX` | 16 | 票据密钥解析缓存条目上限（LRU 驱逐，只缓存强且独立的安全判定）；容量依据需按并发票据材料输入变体实测 | `<undecided>` / **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `jwt_utils` LRU 容量 | 16 / 64 | 管理端池解析/签发校验按输入快照缓存 16 条、运行时配置校验按全量输入快照缓存 64 条；仅缓存不可变/字符串结果，输入变化自动换 key，缓存大小防配置变体增长；生产材料变体数/内存占用待实测 | `<undecided>` / **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `_DB_RELOAD_MIN_SECONDS` | 0.1s | DB 轮询下限；需集群规模下读压上界测量 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `_ROTATION_PENDING_WARN_INTERVAL_SECONDS` | 300s | `/metrics` 抓取时 pending 指标刷新失败的日志限频窗口，避免高频抓取刷屏；按 scrape 频率与告警响应时效待生产实测 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| `security_keyring_store._ASSEMBLY_WARN_INTERVAL_SECONDS` | 60s | 装配失败/契约校验失败告警限频窗口，复用 `_LOAD_WARN_INTERVAL_SECONDS` 同口径 60s；首次失败立即告警（哨兵 None），持续故障不刷屏；告警响应时效/日志量待实测 | **INSUFFICIENT DATA TO VERIFY**（待实测） |
| 011 `--batch-size` 默认 | 500 | 隔离库 39,799 行/3000 信封：优化前 apply 641s（逐条无索引全表扫描），已改为主键定位 apply + row_pk 回滚；**优化后生产/等规模耗时与锁等待待 B-01 复测**，默认值可命令行覆盖 | 待决策 |
| 011 keyed 扫描 fetch 批大小 `_SCAN_FETCH_BATCH_SIZE` | 1000 行 | `_scan_keyed_rows` 用 `fetchmany(1000)` 流式取候选行，限制 Python 侧候选/主键映射内存峰值；1000 行为内存与查询往返的折中，非 `--batch-size`（后者控制备份+UPDATE/提交批）；生产等规模内存/耗时待 B-01 实测回填 | **INSUFFICIENT DATA TO VERIFY**（待实测；B-01） |
| 轮换告警失败阈值 | 1h 内 >0 次 | 轮换失败不允许静默；单次失败即告警 | 有来源（失败即异常） |
| 轮换未成功告警阈值 | 40 天 | 30 天默认轮换周期 + 10 天宽限余量（规则占位，生产实测后可调） | 推导，待实测回填 |
| pending 滞留告警阈值 | 3600s | 默认 propagation 5s，pending 应在一个周期内 finalize；1 小时为运行上界（占位，实测后按 P99 调整） | 推导，待实测回填 |

> 以上「待实测回填」项已登记在 §9 待决策清单；在实测前不声称生产阈值已校准。

## 10. 测试与证据

* 轮换/密钥环导入/退役明文清理的审计事件：`security_key_rotation`、`security_key_rotation_error`、
  `security_keyring_import`、`security_plaintext_scrub`（detail 只含 operation/domain/trigger/outcome/counts，不落密钥材料/路径）；轮换在 mgmt 进程通过审计桥写 `audit_logs`，CLI 直接写审计行。
* `tests/kernel/test_security_key_rotation.py`：三域生成/宽限（默认 `llm_broker` 由票 TTL 推导 ≈70min；显式宽限小于当前票 TTL 拒绝轮换，`--status` 给 `grace_ttl_error` 与 `warnings`）、`retire_after`、首轮基线→到期轮换→宽限后 prune、current 永不删、
  未到期/无到期 key 不写文件、env-only 与关闭域跳过、非法配置不落盘、dry-run、原子写失败保留原文件、
  权限/备份 0600、**属主保留（成功 chown 后 replace；无法保留则 fail-closed）**、`--now`、`--status`
  不泄露 secret、调度器幂等；**mode 校验**（未声明/非法自动不执行、`enabled=false` 忽略非法 mode、
  手动未声明按单机原子）、**shared**（leader key 为 realpath sha256、**TTL 按启用域数放大**、leader
  忙/DB 异常 fail-safe 不写、两阶段 stage→等待→finalize、宽限/prune、pending 恢复/丢失/current 被改
  清 pending 并清理孤儿 key、多域串行、手动 shared rotate/prune、shared dry-run 不加锁不等待）、
  scheduler 在未声明 mode/leader 忙时不写；**Round9 新增**：CLI 全动作先绑定 ports、shared 绑定后再抢
  leader、绑定失败/PortNotBound 退出 1、leader 忙仍退出 0、`--status`/dry-run/shared prune no-op 不抢锁；
  **Round10 补强**：只读/import 动作也绑定 ports，`read_raw_state()` 对装配失败限频 warning 并用
  `assembly:` 错误前缀区分 DB 故障；Local 契约复用 kernel 表名/键名与共享方言校验，缺表返回 False、
  异常告警上抛；补 Local 四方法端到端与 SQLite/MySQL 校验覆盖、pending 首次告警 sentinel 修复、
  通配 `--rotate` 非法 mode/全无池/缺配置退出 1、文件锁 POSIX 失败 fail-closed / 无 fcntl 平台进程锁
  回退、锁内 mode 变化中止不写、shared pending 孤儿清理。
* `tests/kernel/test_user_jwt_pool_validation.py`：池非法 fail-closed、旧 kid 验签保留/短 secret 拒绝、
  无池时**生产判据（含 DB/主机 prod 标记）→ 无池禁止签发**（强 `JWT_SECRET` 也不放行）、非生产 env/
  开发随机回退不变、热加载好→坏→好、`main.py`/`grape_server.py` 启动门禁在 dev 与 production 都报明确
  池错误/生产判据无池拒绝。
* `tests/api/test_admin_jwt_separation.py` / `tests/api/test_security_review_fixes.py`：管理端运行时材料
  校验（热改池复用 `JWT_SECRET`/`jwt.secret_keys` → 签发抛错、旧/伪造 admin token 验签拒绝；env 弱/
  复用拒绝；缓存按原始输入失效）、`credential_key_material_error_for` 对 JWT 侧材料/dev 公钥的拒绝、
  凭据启动门禁与 011 目标 kid 材料校验。
* `tests/kernel/test_credential_key_separation.py`：运行时不依赖 mgmt 启动门禁也拒绝复用材料/dev 公钥
  签发（`KeyringConfigError`）、kid 严格规范化（strip + 白名单；坏 base64/长度/空 kid 整环拒绝签发，
  读侧/audit 保留有效项）、011 目标材料复用/dev 公钥拒绝、未登记扫描/拓扑/DB 异常退出码。
* `tests/kernel/test_migration_011_unlisted_scan.py`：未登记命中阻止 dry-run/apply、`--accept-unlisted`
  继续且不动未登记列、`--no-scan-unlisted` 文案不再声称“自检通过”（明确“跳过、覆盖未证明”）、清单表
  未列列也扫、备份/internal 表不扫、扫描异常/DB 连接/拓扑异常 exit 2。
* `tests/kernel/test_credential_derived_read_gate.py`：开关真值、默认关、开时阻断派生读、环内显式 kid
  （含 derived 家族）仍可解、告警一次不含密钥材料、env 回退与回滚恢复。
* `tests/kernel/test_security_hot_reload.py`：创建/修改/删除热加载、TTL 与 `reload()`/
  `reload_if_changed()`、**last-known-good（坏 JSON/删除/读取失败/字段类型错误保留旧配置并恢复；生产
  JWT 池不被清空降级）**、池解析缓存清空、三域池热轮换、env 回退行为不变。
* `tests/api/test_security_rotation_wiring.py`：`main.py` / `grape_server.py` 的 lifespan 启动/停止
  调度器；`configs/security.example.json` 默认关闭与默认值（`mode=""`、`propagation_seconds=5`、
  周期 30d、宽限 30d/70min（票 TTL 推导））。
* 这些测试中的 leader 锁/传播等待以 fake/替换实现为主；真实 DB leader、共享盘、多实例/NTP 演练（C-05）
  仍为待完成证据项（见 §9）。

## 11. 相关文档

* 管理端密钥池、用户 JWT 池严格校验与 `kid` 验签：`docs/security/admin-auth-and-xff-hardening.md`
* 凭据信封密钥（`credential_keys`）、011 未登记扫描/派生读开关与启动门禁 checklist：
  `docs/security/credential-key-separation.md`
* LLM broker 票据契约与轮换：`docs/design/llm-broker-random-token-spec.md`
* 部署与开启步骤：`SETUP.HUMAN.zh.md`「生产与安全配置」
- [轮换模块拆分设计（CS1-01）](rotation-module-design.md)
