# Plan — Issue #5985

## 技术方案

`--diff` 是 PR 门禁口径，base 引用必须由调用方给：缺参、空白参数一律 rc=2 并打印用法（fail-closed），不再回落到 `HEAD~1`。同时让 `scan_diff` 返回扫描统计，由 `main` 在结果前回显 `diff <base>..HEAD 扫 N 个文件 / M 行新增`。

### 改动点

| 位置 | 改动 |
|------|------|
| `scripts/check-doc-redaction.py` 模块 docstring | 补 `--diff <base-sha>` / `--files` 两条用法 |
| `scan_diff` | 返回 `(hits, stats)`，`stats={"files": 变更文件数, "added": 新增行数}`；文件集取 `+++ b/` 头，新增行数取 `+` 行 |
| `main` `--diff` 分支 | `len(args) < 2 or not args[1].strip()` → stderr 用法 + rc=2；否则 `hits, stats = scan_diff(base)`，先打印 `docs-redaction: 扫描范围 diff <base>..HEAD 扫 N 个文件 / M 行新增` |

### 为什么是 fail-closed 而不是静默回落

回落值不是调用方声明的基线：`HEAD~1` 在任何多提交 PR 上都会漏掉前序提交，而「漏扫」与「无命中」在输出上不可区分——这正是门禁空转的成因。调用方（`scripts/check-all.sh`）本来就只在 `GRAPE_PR_DIFF` 非空时调用 `--diff`，加上必填不影响现有链路。

### 测试 seam

端到端：在临时 git 仓库里构造两次提交，以子进程方式跑脚本本体（`python3 scripts/check-doc-redaction.py --diff HEAD~1`），断言退出码、stdout 的命中行与扫描范围行。不 mock git，覆盖真实调用链。

## 风险

- 其它未在仓库内登记的调用方若依赖「`--diff` 缺省 HEAD~1」会被 rc=2 打断：该行为本身是缺陷面，改后报错可见、可修；`--dir` / `--files` 入口不变。
- `git diff` 的 `+++ b/` 头在 `--no-prefix` 等外部配置下会变形：脚本未开启该配置，调用方均为默认 git 环境。

## 测试

- `tests/test_check_doc_redaction_diff.py`：缺参/空参/无效引用 rc=2；命中 rc=1 且回显范围；安全改动 rc=0 且 `1 个文件 / 1 行新增`；无改动 rc=0 且 `0 个文件 / 0 行新增`；删除文件计入变更文件数。