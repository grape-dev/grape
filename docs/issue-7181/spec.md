# Issue #7181 — 文件写入/编辑保留内容末尾换行

## 目标

平台文件服务写入与编辑按传入字节落盘，使「补文件末尾换行（EOF newline）」类整改可就地闭环；
「仅追加一个末尾换行」的编辑生效，内容完全相同的写入仍判无变化。

## 现状

- 引擎把整文件内容经 `fs/write_text_file` 交给客户端落盘，客户端用文本模式 `open(path, "w")` 写入：
  换行按平台默认转换，写后没有任何字节校验，回执固定 `{}`——写入是否与请求一致无人验证。
- 读侧 `errors="replace"`：非 UTF-8 字节被替换成 U+FFFD，读→写一圈内容已被改写。
- `aishell` 后端 initialize 声明了 `fs.writeTextFile`，客户端却继承基类的 `-32601`
  「method not found」——声明的能力没有对应实现。

## 期望

- 写入：`content` 编码成 UTF-8 字节落盘，落盘后再读回逐字节比对；不一致即报错，不谎报成功。
- 回执：区分 `created` / `content` / `trailing_whitespace_only` / `identical`，
  使调用方能把「仅尾部空白/换行差异」与「内容相同」分开对待。
- 读取：`surrogateescape` 解码，读到的文本写回后字节不变。
- 相同内容重复写入不落盘（不产生无意义的重写与 mtime 抖动）。

## 范围

In：

- 平台侧文件服务（ACP 客户端 `fs/read_text_file` / `fs/write_text_file`）的字节语义与回执；
- 声明了 fs 能力的引擎一律走同一实现（hwcloud、aishell），三态契约测试。

Out：

- 引擎自带工具（write_file/edit_file 的模型侧实现）仍由各引擎负责；平台只保证自己服务的字节口径并在回执上标注差异；
- 不做行尾风格归一（CRLF↔LF 转换）、不批量重写存量文件、不改 tool 参数 schema。

## 验收

- [x] 写入不带尾随换行的文本，落盘后末尾无额外换行；写入带尾随换行的文本，该换行保留。
- [x] 对已有文件写入「仅多一个末尾换行」的内容，实际改写生效，回执标 `trailing_whitespace_only`。
- [x] 内容完全相同的写入回执 `identical`，磁盘字节与 mtime 不变。
- [x] 回执可区分「仅尾部空白/换行差异」与「内容相同」。
- [x] `fs/read_text_file` 读到的内容写回后字节一致（含非 UTF-8 字节）。
- [x] 声明 fs 能力的客户端（hwcloud / aishell）行为一致，现有测试全部通过。

## 优先级

P2（工具层正确性，影响自动化整改闭环）。