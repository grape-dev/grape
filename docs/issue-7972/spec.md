# Issue #7972 — 补齐 worker / kernel / sandbox 跨平台 JSON 与配置文件读写的 encoding="utf-8"

Target Branch: dev

## Objective
为 worker / kernel / sandbox 中 JSON 数据与配置文件文本读写路径统一显式传入 encoding="utf-8"，避免 Windows GBK 等非 UTF-8 默认编码平台上的编码不一致、乱码与 UnicodeEncodeError/UnicodeDecodeError。

## Scope (In)
- src/domains/runtime/engine/cloud_worker.py、agent.py 的缓存与配置文件文本读写。
- src/kernel/crypto.py 的 configs/crypto.json 读取。
- src/domains/runtime/agents/codearts_acp.py 的文本写入。
- src/domains/runtime/agents/sandbox/audit.py、bootstrap.py、overlay.py、stage2.py、backends/cubesandbox.py、backends/devbox.py 的 JSONL、config、SSL 证书、审计路径事实文件等文本读写。

## Out of Scope
- 二进制 IO。
- Linux /proc 专用读取。
- 与编码无关的逻辑、格式化与重构。

## Acceptance Criteria
- 上述跨平台 JSON/配置读写均显式指定 encoding="utf-8"。
- 在模拟非 UTF-8 默认编码环境（GBK）下读写含中文与非 GBK Unicode 字符的缓存/配置/审计文件不抛编码异常、不产生乱码。
- 存量旧默认编码（GBK）审计 JSONL 文件升级后可读（读取回退系统默认/GBK）、写入前迁移为 UTF-8 并可通过 verify，追加后保持哈希链连续。
- 相关模块既有测试通过。
- 未改动二进制 IO 与无关逻辑。
