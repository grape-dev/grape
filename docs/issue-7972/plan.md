# Issue #7972 — 方案设计

Target Branch: dev

## 方案
按 Issue 列举位置逐文件审计文本模式 open() / read_text() / json.load / json.dump 调用，仅补充 encoding="utf-8" 参数，保持原有原子写、目录创建、权限位设置与异常处理语义不变。

## 改动清单
- cloud_worker.py：sandbox_server 缓存、probe_state 缓存、provider_configs 缓存、whoami 缓存读写。
- agent.py：codearts 权限配置与 sandbox 配置写入。
- kernel/crypto.py：crypto.json 读取。
- codearts_acp.py：文件夹信任锁文件文本打开。
- sandbox/audit.py：审计 JSONL 追加、扫描、校验与 prev_hash 读取；读取按 UTF-8 单次读入，仅当解码失败时按系统默认/GBK 重开回退（不做全量预扫）。写侧初始化在写锁外单次读入并判定编码，UTF-8 直接复用该次读入取 prev_hash；仅当判定为存量旧编码时进入写锁、重新读入并原子迁移为 UTF-8（临时文件 + 权限位 + os.replace），锁内不做常规 UTF-8 路径的全量扫描。
- sandbox/backends/cubesandbox.py：cubesandbox-config.json 读取、SSL 证书读取/落盘、bridge.py 源码读取。
- sandbox/backends/devbox.py：devbox-config.json 读取。
- sandbox/bootstrap.py：审计可写性探测、审计路径事实原子发布与读取。
- sandbox/overlay.py：processes.json 占位创建。
- sandbox/stage2.py：ready 文件写入。

## 测试
新增 tests/runtime/test_issue_7972_utf8_io.py，通过将未指定编码的文本 open 强制为 GBK 模拟非 UTF-8 默认编码环境，覆盖 whoami 缓存、审计 JSONL、cubesandbox/devbox 配置、审计路径事实文件与 crypto.json 读取；并覆盖存量 GBK 审计 JSONL 读取回退、升级迁移、追加与 verify 链连续性。

## 覆盖证据
对改动清单内源文件做 AST 扫描（文本模式 open/read_text/write_text），未显式指定 encoding 的剩余 0 处；agent.py 仅余 /proc 读取与 os.open 二进制 fd，属 spec Out of Scope。
