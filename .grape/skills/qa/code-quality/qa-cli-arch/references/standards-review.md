# 标准域审查判据（auth / 仓库平台 / 配置卡）

本文件供 QA 在「变更命中标准域」时逐条判定。只判本次新增/修改行；存量实现按豁免处理，不回溯。

## 1 触发判定（只看变更文件）

```bash
grape pulls files <owner/repo> <pr_number> > /tmp/f.raw 2>/dev/null
grep -oE '[A-Za-z0-9_./-]+\.(py|js|json|yaml|yml|sql|md)' /tmp/f.raw | sort -u > /tmp/f.txt

FAM=""
grep -qE '^src/kernel/auth_sdk/|^src/domains/mgmt/auth/|^src/domains/platform/migration\.py' /tmp/f.txt && FAM="$FAM auth_channel"
grep -qE '^src/domains/runtime/vcs/|^src/domains/contracts/' /tmp/f.txt                          && FAM="$FAM vcs_platform"
grep -qE '^configs/.*\.json$' /tmp/f.txt                                                        && FAM="$FAM card_config"
grep -qE 'oauth_providers_config|vcs_providers_config|/webhook/' /tmp/f.raw                       && FAM="$FAM card_or_webhook"
```

命中任一族 → 必须产出 `standards` 字段并按第 3 节逐条判定；未命中 → `"standards": {"required": false}`。

## 2 五族与实测锚点（grape-dev/grape）

| 族 | 路径 | 判据锚点 |
|----|------|---------|
| auth_channel | src/kernel/auth_sdk/**、src/domains/mgmt/auth/**、src/domains/platform/migration.py | channel_strategy.py 注册表；provider_link.py 链接注册；grape_account_db.py 读 oauth_providers_config |
| vcs_platform | src/domains/runtime/vcs/**、src/domains/contracts/** | platform_card.py build_platform_card（Builder 即校验 invariant）；api_client.py VcsApiClient；dialects.py 方言；adapter.py 适配器端口 |
| card_config | configs/**.json、meta 键 oauth_providers_config / vcs_providers_config | 配置即接入；不得用代码字面量替代卡字段 |
| webhook | /webhook/{provider} 相关 | platform_card.py 的 webhook_path 形态校验 + 路由注册处 |
| catalog | 「支持的平台/渠道」集合的消费点 | 集合必须由卡/注册表派生，不得写字面量列表 |

## 3 判定项（S1–S7）

| id | 判据 | miss 形态 |
|----|------|----------|
| S1 注册 | 新渠道在 channel_strategy 注册表新增条目 | 无 register/注册表行 |
| S2 契约 | 实现 initiate 与 handle_callback，产出同一身份声明结构 | 缺任一步 |
| S3 卡字段 | 不出现 client_id / client_secret / scopes 字面量 | 出现字面量 |
| S4 无分支 | 不出现 `provider == "x"` / `type == "x"` 字面量分支 | 出现（记 file:line） |
| S5 目录派生 | 平台/渠道集合从卡派生 | 新增字面量列表 |
| S6 凭据形态 | token 不进 URL、不写日志、不落盘 | `https://oauth2:<t>@` 或写日志 |
| S7 拒绝语义 | 未注册 type / 未注册平台显式拒绝（有实现或用例） | 缺 → verified=false，禁止当通过 |

## 4 结论字段（写入 tasks complete 的 JSON）

```json
"standards": {
  "required": true,
  "families": ["auth_channel"],
  "checks": [{"id": "S4", "hit": false, "evidence": "src/kernel/auth_sdk/channel_strategy.py:88"}],
  "missing": ["S4"],
  "verified": true
}
```

- `required=true` 且 `missing` 非空 → conclusion 必须为 `needs_changes` / `needs_major_changes`，并在总结评论里逐条列出 file:line。
- `S7` 在 diff 上无法判定时写 `"verified": false` 并在评论注明「语义未验证」，不得默认通过。
- 单个 PR 只输出一个 `standards` 对象；多族合并写入 `families`。

## 5 已知边界

QA 只读、无仓库工作区、不跑 pytest（见 SKILL.md 安全硬约束），因此本审查是 diff 级判定，不是执行级验证。
S4/S5 的执行级真源是仓库内 CI 守卫（AST：平台名字面量分支归零）；PR 若新增守卫用例，把它作为 evidence 记录。

## 6 与知识库的关系

一次 miss（同一 S 项）在 30 天内出现 ≥3 次 → 该判据升级为仓库内守卫用例（先写守卫再修）；本文件的表格只保留「为什么与反例」，判据以守卫用例名为锚。