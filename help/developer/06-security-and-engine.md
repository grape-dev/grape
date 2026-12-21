# 7. 安全与引擎调度

## 7.1 JWT_SECRET（强制修改）

**在哪配**：环境变量 `JWT_SECRET`（`grape.env` / systemd `EnvironmentFile`，重启生效）；或 `configs/security.json` 的 `jwt.secret_keys`（kid 轮换格式，见下；池与 `kid_current` 约 1s 内热加载，无需重启）。

**配置示例**（`grape.env`）：

```bash
JWT_SECRET=<your-strong-random-secret>
```

- **生产门禁**：`env=production` 时启动会做安全检查，`JWT_SECRET` 为空或命中不安全默认值（如 `change-me-in-production`）将**拒绝以生产模式启动**；生产判据（`env=production` 或 DB/主机 prod 标记）下还必须配置 `jwt` 轮换池（`secret_keys` + `kid_current`），无池即使 `JWT_SECRET` 很强也禁止签发。启动门禁只在 mgmt（`main.py`/`grape_server.py`）启动时执行：运行中热改 `env=production` 不会重跑门禁，确认配置后应重启复验；runtime/event/insight 不跑该门禁，相关配置在首次使用/首次签发验签时才失败，需逐进程核对。**last-known-good**：已成功加载过 `security.json` 后，读取/解析失败、缺失、顶层非对象或已知字段类型错误 → 保留上次成功配置并告警（不清空、不降级生产判据）；`reload()`/`reload_if_changed()` 只有成功才替换，文件恢复后自动重读。**首次启动无 last-good** 时缺失按空配置、坏 JSON 返回空并重试，故生产判据要同时设 `GRAPE_HOST_ENV=production`/prod DB 标记兜底（详见 [docs/security/key-rotation.md](../../docs/security/key-rotation.md) §6）。
- **用户 JWT 池严格校验**：`jwt.secret_keys` 非空或 `jwt.kid_current` 非空时，池语法、`kid_current` 命中、每个 secret ≥32、不能只有 `kid_current` 无池；非法时 `validate_jwt_secret()` 为 False、用户 token 签发抛 `RuntimeError`（**不回退 `JWT_SECRET`/随机**），mgmt 启动门禁在**任何环境**都报 `JWT 密钥池配置错误：...` 并拒绝启动。**生产判据（`is_production()` 或 DB/主机 prod 标记）命中且无池 → 同样禁止签发（强 env 也不放行）、生产门禁要求配池**；非生产无池才保留 env/开发随机回退。**验签**：池内 <32 的 kid 即使 `kid_current` 命中或 token `kid` 命中也会被拒绝；≥32 旧 kid 仍可验；池语法错误时旧 kid 也验不了；无 `kid` 旧 token 保留 env `JWT_SECRET` 回退（生产下不能据此签发）。**管理端运行时材料校验**：生产判据下签发/验签/热加载复用 `admin_jwt_config_error`（池/env 复用 `JWT_SECRET`/`jwt.secret_keys`、env 过短、生产无池无 env 均拒绝；热改池复用材料后签发抛错、旧/伪造 admin token 验签拒绝；开发态无池无 env 兼容保留）。详见 [docs/security/admin-auth-and-xff-hardening.md](../../docs/security/admin-auth-and-xff-hardening.md) §1.2/§1.4。
- kid 轮换（`security.json`）：`jwt.secret_keys` 格式 `kid1:secret1,kid2:secret2`，`kid_current` 指定当前签发密钥；留空则回退 `JWT_SECRET` 环境变量（无轮换，仅非生产/迁移兼容）。可手动（`scripts/rotate_security_keys.py`）或开启 `key_rotation` 自动轮换（默认关；需显式 `mode`：单机 `single_host`，多主/多实例 `shared` 且所有签发/验签方共享同一份 `security.json` 的同一 realpath/挂载；shared 用 DB leader + 两阶段，leader TTL 按启用域数放大；独立 CLI shared 操作先绑定 kernel ports，绑定失败/PortNotBound 退出 1，leader 忙/DB 锁异常 fail-safe 退出 0（`--status`/`--dry-run`/无待办不绑定；通配 `--rotate` 全域名无池/`security.json` 缺失/非法 mode 退出 1；shared `--prune` 无到期 key 不抢 leader）；`llm_broker` 默认宽限按票 TTL+余量推导（默认 70 分钟），显式小于票 TTL 拒绝轮换（`--status` 给 `grace_ttl_error`/`warnings`）；`single_host` 不等待传播，默认 systemd `--workers 2` 请设单 worker 或改 shared；文件锁失败 fail-closed、原子写保留属主、pending 异常清理孤儿 key；B-01/B-02/C-05 证据项未关闭——见 [docs/security/key-rotation.md](../../docs/security/key-rotation.md) §9）。

**如何验证**：重启后登录一次 → 会话正常；将 `JWT_SECRET` 改为默认弱值再以生产模式启动 → 启动日志出现安全门禁报错，即门禁生效；把 `jwt.kid_current` 改成池外值再启动 → 应出现 `JWT 密钥池配置错误：jwt.kid_current 不在 jwt.secret_keys 中`（开发/生产都应拒绝启动）；生产判据下清空 `jwt` 池、保留强 `JWT_SECRET` → 启动/签发应失败；把某旧 kid 的 secret 改成 <32 → 该 kid 的 token 验签应拒绝。

## 7.2 第三方凭据加密（credential_keys）

**在哪配**：`configs/security.json`（复制 `security.example.json`）。`credential_keys` / `credential_kdf_salt` 受进程内 latch 约束，**重启生效**（换钥需按 011 类迁移重封存量；`key_rotation` 不自动轮换它）；池与策略的热加载不改变该约束。详见 [docs/security/credential-key-separation.md](../../docs/security/credential-key-separation.md)。

**配置示例**：

```json
{
  "env": "production",
  "jwt": {
    "secret_keys": "k1:<secret1>,k2:<secret2>",
    "kid_current": "k1"
  },
  "credential_keys": "prod:<base64-32byte-key>"
}
```

- `credential_keys`：第三方凭据的 AES-256-GCM 加密密钥，格式 `kid:base64key`（32 字节）；生产判据下必须显式配置独立 kid（留空仅在开发/测试可从 `JWT_SECRET` 派生，生产 fail-closed 拒绝）。kid 先去空白且仅允许 `[A-Za-z0-9_.-]`；空/非法 kid、坏 base64/长度 → 启动门禁报错、运行时签发整环拒绝（`KeyringConfigError`），读侧/audit 保留有效项；日志只记序号/kid/原因，不回显密钥。
- **材料独立性**：独立 kid 不得复用 `JWT_SECRET`/`jwt.secret_keys` 的原文/base64/sha256/HKDF，也不得等于内置 dev 公钥 `b"0"*32`；该检查由 `credential_key_material_error_for` 统一用于启动、运行时（含未经 mgmt 门禁的 worker/runtime）与 011 目标 kid；命中即拒绝签发/迁移（读侧保留该 kid 解历史信封）。
- 生成方式：`python3 -c "import base64,secrets; print('prod:'+base64.b64encode(secrets.token_bytes(32)).decode())"`
- 存量迁移 011（`scripts/migrations/011_rewrap_derived_credential_envelopes.py`）：**apply 期间必须维护窗口停写**；默认扫描未登记表列疑似历史信封（命中未 `--accept-unlisted` 时打印 `table.column=count`、不打印值并 exit 2；`--no-scan-unlisted` 明确「未登记扫描已跳过，覆盖未证明」、**不再显示「自检通过」**，apply 仍可 exit 0）；目标 kid 属派生/dev 家族、等于 dev 公钥、复用 JWT 材料或 kid 非法 → exit 2（校验通过前不打印「（独立密钥）」）；DB 连接/拓扑/计划/备份/改写/复核异常统一 exit 2（备份/改写异常提示部分数据可能已提交，停写复核后重跑）；`--apply` 后复核/再 dry-run 干净（exit 1 表示仍有可迁移残留需重跑；exit 3 表示不可解残留需重配）；只有 MANIFEST 0 残留 + 未登记扫描通过 + 停写确认才能认定与 `JWT_SECRET` 脱钩。**B-01 回滚演练/规模测量、C-05 shared 真实演练未完成**（见 docs/security/key-rotation.md §9 与 credential-key-separation.md §4）。详见 [docs/security/credential-key-separation.md](../../docs/security/credential-key-separation.md) §3。
- **派生只读开关** `GRAPE_FORBID_DERIVED_CREDENTIAL_READ`（默认关；`1/true/yes/on` 开启；env 变更需重启）：开启后密钥环未命中不再按 `JWT_SECRET` 派生回落（返回 None→`UnknownKeyError`/凭据缺失，告警一次）；环内显式 kid（含显式 `dev`/derived 条目）仍可解；`dev` 环外本就不回落。**必须等 011 清零+未登记扫描通过后按「逐台 canary 开启并重启 → 全量」推进**；取消 env 重启即回滚。011 未清零就开启会导致旧派生信封不可解。
- **4 台主控 + worker 必须使用同一 kid 集合**：一方写入的 `env_extra` 信封若 kid 不在另一方的密钥环内，会被按空 env 处理；上线前逐进程核对 `security.json`/env 一致（启动门禁只在 mgmt；runtime/event/insight 首次读写才失败，见 [docs/security/credential-key-separation.md](../../docs/security/credential-key-separation.md) §3.5 与 [docs/security/key-rotation.md](../../docs/security/key-rotation.md) §9）。
- 统一历史 kid 集合自检（可选）：环境变量 `GRAPE_REQUIRED_CREDENTIAL_KIDS`（逗号分隔，如 `cred1,cred2`）。启动时对不在本进程密钥环内的声明 kid 打 WARNING，接入 Loki 后可在换版/扩容时发现配置漂移；未设置时只做本进程环自检。
- 生产环境当前签发 kid 永不选择内置 `dev`（公开常量）；`dev` 仅保留用于解历史信封，存量 `kid=dev` 行由 [#4367](https://gitcode.com/grape-dev/grape/issues/4367) 统一重加密。

**如何验证**：配置后新增一个引擎凭据（控制台「引擎管理」）→ DB 中该凭据密文存储；解密使用正常即生效。启动日志检查 `credential keyring` 相关 WARNING/ERROR；开派生只读开关后检查关键路径无 `UnknownKeyError`/凭据缺失，必要时取消 env 重启回滚。

## 7.3 COOKIE_SECURE（HTTPS）

**在哪配**：环境变量 `COOKIE_SECURE`。重启生效。

- `COOKIE_SECURE=true`（默认）：Cookie 仅经 HTTPS 传输——生产 HTTPS 部署的正确姿势。
- `COOKIE_SECURE=false`：仅用于 HTTP 开发环境。

**如何验证**：HTTPS 域名下登录 → 浏览器开发者工具中会话 Cookie 带 `Secure` 标记。

## 7.4 登录白名单（login-whitelist.json）

**在哪配**：`configs/login-whitelist.json`（复制 `login-whitelist.example.json`）。重启生效。

**配置示例**：

```json
{
  "whitelist": [
    "<allowed-gitcode-username>",
    "<allowed-github-username>"
  ]
}
```

- 填 GitCode / GitHub 的**用户名**（OAuth 登录后按对应用户名列校验）。
- 与**注册白名单**（邮箱/域名）相互独立：本文件只管 OAuth 登录放行；注册开放开关与注册白名单另由注册策略控制。

**如何验证**：白名单内用户名可正常 OAuth 登录；名单外用户名登录被拒，即生效。

## 7.5 引擎调度（engine-selection.json）

**在哪配**：`configs/engine-selection.json`（复制 `engine-selection.example.json`）。重启生效。

**配置示例**：

```json
{
  "enabled": true,
  "scopes": ["repo", "global", "local"],
  "rule": "order",
  "filters": {
    "only_online": true,
    "only_healthy": true,
    "only_installed": true
  },
  "local_priority": 90
}
```

| 字段 | 说明 |
|------|------|
| `enabled` | 引擎调度开关 |
| `scopes` | 参与调度的引擎来源范围（仓库级 / 全局 / 本机） |
| `rule` | 选择规则（`order` = 按序回退） |
| `filters.only_online` / `only_healthy` / `only_installed` | 只选在线 / 健康 / 已安装的引擎（未安装引擎不会被误选） |
| `local_priority` | 本机引擎优先权重（默认 90，越高越优先） |

**如何验证**：控制台「系统监控 → 引擎状态」中离线/不健康引擎不再被分配任务；会话主引擎按 `scopes` + `local_priority` 顺序解析（启动会话的日志会打印引擎选择结果）。

> ⚠️ **注意**
>
> 无可用引擎时行为是**明确不可用**，不会隐式回退到默认引擎——看到「无引擎」报错请先检查 `scopes`/`filters` 是否把可用引擎全部过滤掉了。
