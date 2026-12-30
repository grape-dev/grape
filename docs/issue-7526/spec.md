# Issue #7526 — fs 能力声明面与 ACP 回执兼容

## 目标

收敛 PR #4054（Issue #7181）遗留两项：`fs/write_text_file` 回执不符合 ACP
响应形状；探活声明 `fs` 能力却不服务，且能力声明守卫只覆盖 `agents/*_acp.py`。

## 期望

- 写回执的规范 `result` 不带自造字段，变更信息放在 ACP 扩展位
  `result._meta.grape`，保留 `created` / `content` / `trailing_whitespace_only` /
  `identical` 四类语义。
- `aishell` 探活不声明 `fs`；对未声明支路的入站请求回 `-32601`，通知忽略。
- 能力声明守卫扫描 `src/**`、`apps/**` 全部 Python 文件：声明 `fs` 却无同模块
  服务实现即失败，并给出 `file:line`。

## 范围

In：`acp_client.py` 回执形状；`engine/agent.py` 探活声明面与入站请求应答；
`tests/runtime/test_issue_7181_file_byte_semantics.py` 守卫扩面与断言。

Out：`file_bytes` 字节语义、引擎侧模型工具、行尾归一、#4054 已定的落盘行为、第三方
ACP 客户端。

## 优先级

P2。
