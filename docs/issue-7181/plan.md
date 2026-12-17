# Issue #7181 — 方案设计

## 决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 落盘方式 | 文本模式 `open(w)` / 二进制 `open(wb)` | 二进制 | 文本模式按平台默认转换换行，写入字节不再等于请求字节 |
| 写入校验 | 信任写入返回值 / 写后读回比对 | 读回比对 | 回执必须反映磁盘事实，写入失败不能被吞成成功 |
| 差异口径 | trim 后比较 / 原始字节比较 | 原始字节 | trim 会把「仅尾部换行」这种合法改动判成相同，正是本次缺陷 |
| 收口位置 | 各引擎各自实现 / 平台侧单一实现 | 平台侧单一实现 | 声明 fs 能力的引擎共用一份落盘语义，行为一致可测 |

## 实现

新增 `src/domains/runtime/agents/file_bytes.py`，作为平台侧唯一文本落盘实现：

- `encode_content` / `decode_content`：UTF-8 + `surrogateescape`，读写成对，非 UTF-8 字节往返无损。
- `classify_change(before, after)`：按原始字节判定
  `created`（原无文件）/ `identical`（字节相同）/ `trailing_whitespace_only`
  （去掉尾部空白后相同）/ `content`（内容不同）。
- `write_text_exact(path, content)`：
  1. 读旧字节，与新字节相同则直接返回 `identical`，不重写（不抖 mtime）；
  2. 入参路径 `realpath` 解析后，同目录临时文件写入 → 沿用目标文件权限（目标不存在时按
     `0666 & ~umask`，即 `open()` 新建成什么就是什么）→ `os.replace` 原子替换；
     有其它硬链接的文件就地重写，避免替换 inode 把同一文件的其它名字解绑；
  3. 读回逐字节比对，不一致抛 `FileByteMismatch`。
- `read_text_exact(path)`：二进制读 + `surrogateescape` 解码。

ACP 客户端（`acp_client.py`）新增 `_serve_fs_read_text_file` / `_serve_fs_write_text_file`
两个共用 helper：前者回 `{"content": ...}`，后者回 `{"bytesWritten": n, "change": kind}`；
错误码沿用既有 `-32000`，非字符串 content 回 `-32602`。基类的 `-32601` 兜底保留——
没有声明 fs 能力的引擎（hermes / codearts）不走客户端落盘，行为不变。

`hwcloud_acp.py` 的两个 handler 改为委托 helper；`aishell_acp.py` 补上同样的委托
（此前 initialize 声明了 `fs.writeTextFile`，handler 却继承 `-32601`）。

## 兼容性

- 写入成功回执由 `{}` 变为 `{"bytesWritten", "change"}`：字段是新增的，ACP 侧对 result
  按不透明对象消费，不解析的引擎不受影响；
- 不改变 tool 参数 schema 与调用方式，不做行尾归一。

## 风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| 引擎自带工具仍在引擎侧裁尾随换行 | 中 | 平台回执标注 `trailing_whitespace_only`，差异可见而非静默；引擎工具归各引擎仓修复 |
| 回执新增字段被下游按严格 schema 校验 | 低 | 字段为新增，不删不改既有键；契约测试锁定三态 |
| `aishell` 从 `-32601` 变为可用 | 低 | 声明即应可服务；此前引擎若走该路径只会得到 method not found |

## 测试

`tests/runtime/test_issue_7181_file_byte_semantics.py`：

- 服务三态：写入无尾随换行 / 带尾随换行 / 仅追加换行 / 完全相同 / 内容变更；
- 回执与磁盘一致：`bytesWritten` 等于落盘字节数，`identical` 不改写文件；
- 读回写回字节一致（含 0x80 等非 UTF-8 字节）；
- 落盘不改文件身份：新建文件权限等同 `open()`、经符号链接写入落在目标上、硬链接不断链；
- ACP 契约矩阵：从各 `*_acp.py` 的 `initialize` 能力声明派生被测客户端（当前 hwcloud / aishell），
  逐条验证上述三态；并断言「声明了 fs 能力就必须覆盖两个 handler」，锁住「声明能力即按同一
  字节口径服务」。

CI 入口：`.github/workflows/lint.yml` 的 `Issue #7181 file service byte semantics / fs capability
regression` 步骤逐文件登记本套件与 `tests/runtime/test_hwcloud_acp.py`（该 workflow 无目录级兜底）。