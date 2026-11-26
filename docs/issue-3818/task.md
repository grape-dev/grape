# Issue #3818 任务拆解

- [x] T1 载荷审查纯函数模块（归一化 + 规则 + 脱敏 + hash + prompt 反抽）
- [x] T2 熔断台账模块（runtime 表、阈值/开关、dead-letter、fail-open）
- [x] T3 表 DDL / 存量迁移 / 归属登记
- [x] T4 入库侧审查（create/update 400 + 审计；读侧 dispatchable 口径）
- [x] T5 派发侧闸门（scheduler 建 exec 前 + 手动触发；同载荷失败登记）
- [x] T6 prompt 打点元信息化（direct_executor）+ 执行详情脱敏（task_logs）
- [x] T8 回归测试（规则/熔断/闸门/路由）+ 现有 autopilot 套件与架构门禁
- [x] T9 QA #2172 复审整改：绝对路径解释器绕过、多行指令同键、载荷拦截原因文案、告警去重、占位符/公网域名判定、canonical DDL
- [x] T10 迁移号与基线并行合入的 202611250001 撞号 → 与基线合流后采用 202611250004（基线 003 已被 events payload mediumtext 占用；撞号会被判「已执行」永久跳过）
- [ ] T11 运维止血：删除任务 79、吊销 obs AK、失效存量预签名 URL、清理 Loki 日志（本单外，需回执）
- [x] T12 QA #2189 复审整改 Required：占位判定去掉 `your_`/`example`/`getenv`/`redacted` 子串匹配（只认整值模板/占位词/引用）；`remote_fetch_exec` 允许有限个中间管道阶段（`curl|tee|sh`、`curl|cat|sh`、`curl|xargs bash`）
- [x] T13 QA #2189 复审 Optional：伪造哨兵（次数异常）直接返回空串、不回落旧正则抽截断指令
- [x] T14 QA #2189 复审 Optional：基线 `202611250001` 双登记已由基线 2b57597af 统一重编号（001/002/003/004/005）解决，与本单整改合流
- [x] T15 QA #2189 第三轮 Required 1：结构化切段补齐段边界与写入者关联——换行/`&` 作为分隔符（引号感知切段、引号不闭合回落正则）、`-o/--output/-O/--output-document/>` 与同管道组 `tee <f>` 登记为投毒文件、解释器脚本参数或直接执行命中即判定、引号内 `bash -c '<curl|bash>'` 二次扫描、解释器集合补 `.`/`source`
- [x] T16 QA #2189 第三轮 Required 2：内联凭据与 `redact` 左边界统一改 `(?<![A-Za-z0-9])`（`db_password=`/`mysql_root_password=`/`obs_secret_key=`/`aws_secret_access_key=`/`gh_token=` 恢复命中/脱敏；`compass=`/`bypass=`/`mypassword=` 仍不误报）
- [x] T17 QA #2189 第三轮 Optional：台账 fail-open 首次失败打限频 ERROR（`table=` + `stage=` + `exception=<类型>` + `ensure_table=`），`_LEDGER_ALERT_SEEN` 进程内每阶段一次
- [x] T18 QA #2189 第四/五轮 Required：`_inline_script` 剥壳改「首尾同为一种引号才剥一层、可循环多层」（`_unwrap_quotes`，双引号层还原 `\"`/`\'` 字面引号），`_segment_command_parts` 对 token 先剥壳再取基名做纵深；用例按「层数 × 引号种类 × 壳型」矩阵补（2/3 层、外双内单、外单内双、`sh -c`、`eval`、外层带其它命令，反向 `echo`/中继命令不误杀）
- [x] T19 与重写后的基线 `arch-weekly-11-ljt`（`39a7c5938`）合流：本单自有改动以 16 文件为面重建在基线 tip 上（原分支携带的旧基线历史合并提交不再进入 diff），变更面回到本单范围
