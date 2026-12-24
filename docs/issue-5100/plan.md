# Plan: Issue #5100 微信绑定凭证保护收尾

## 范围

Spec 的四项交付里，保存合并语义、保存入口防护与扫码换机器人退役旧安装已在基线落地
（`engine_wiring.sync_installation` 合并存量 config、`chat.update_chat_config` 仅在无真
token 时回填 `app_secret=app_id`、`supersede_prior_wechat_installs`）。本次补齐余项：
占位符凭据的「未完成绑定」语义与存量占位符行的通道页呈现。

## 落点

| 环节 | 模块 |
|---|---|
| 占位符判定 | `adapters/wechat/credentials.py` 纯函数 `credentials_incomplete` |
| 连接入口 | `adapters/wechat/channel.py` `connect()` 在占位符时直接 `PermanentChannelError`，不再进入 `ret=-14` 暂停/告警分支 |
| 安装列表 | `mgmt/routes/im.py` 与 `runtime/routes/im.py` 输出 `unbound` 字段 |
| 通道页 | `views/ImChannel.vue` 徽标优先显示「未完成绑定」，暂停卡片改为重新扫码指引；zh/en 文案 |

## 关键决策

- 占位符 = `bot_token`／`app_secret` 缺失或等于 `app_id`（扫码真 token 与 bot id 不相等）。
- 占位符不走重连：连上去只有会话超时，重连与告警都在误导方向；`PermanentChannelError`
  让本轮停止，重新扫码产生新 bot id 的新安装行。
- 存量行不改库：安装列表按 config 实时判定 `unbound`，避免批量写与误伤真凭证行。
- 前端优先 `unbound` 于 `paused`：历史暂停行仍带 `ret=-14` 健康快照，但界面应首先
  说明「未完成绑定」。

## 验证

- `tests/runtime/im/test_wechat_credential_preserve.py`：占位符安装行在
  `GET /api/im/installations` 标 `unbound=true`，真假凭证行 `false`。
- `tests/runtime/im/test_wechat_channel.py`：`bot_token == app_id` 直接
  `PermanentChannelError`，不建立连接。
- 回归：`tests/runtime/im` 既有渠道健康/安装列表用例、`tests/js/test_im_channel_six_providers.js`。
