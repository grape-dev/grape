# Plan: Issue #8145 — 技能物化落盘保持原始行尾

## 方案

Windows 上 Python 文本模式 `open(..., "w")` 默认将 `\n` 翻译为 `\r\n`，技能物化写文件路径因此把 LF 脚本写成 CRLF。修复方式是在技能物化相关写路径显式设置 `newline=""` 禁用换行翻译；读取打包路径同样设置 `newline=""`，避免读取阶段把 CRLF 规范化，保证物化前后字节级一致。zip 与目录物化使用 `zipfile.extractall` / `shutil.copytree`，本身不做行尾转换，无需改动。

## 改动文件

- `src/domains/runtime/engine/skill_materialize.py`：`materialize_skill_files_atomic`、`write_skill_fallback`、`_atomic_write_text` 写文件改为 `newline=""`。
- `src/domains/runtime/engine/service.py`：`_pack_skill_dir` 读取源文件改为 `newline=""`。
- `tests/mgmt/test_skill_materialize.py`：新增行尾保真与 bash 执行回归用例。
- `.github/workflows/windows-smoke.yml`：新增用例接入 Windows 冒烟门禁。

## 验收

运行 `python -m pytest tests/mgmt/test_skill_materialize.py -q`，并在 Windows 门禁执行新增用例。
