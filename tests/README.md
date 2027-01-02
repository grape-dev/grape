# tests 目录布局（按 domain 规整，Issue #699）

`tests/` 采用与 `src/domains/` 对齐的目录结构，便于按领域定位用例、按领域独立跑回归。

```
tests/
├── conftest.py           # 全局 fixture（测试库隔离 / src 模块与 env 逐用例恢复）
├── mock_db.py            # 共享测试替身
├── contracts/            # 跨域契约（Issue #699 Phase 5 接口、字段/状态契约）
├── kernel/               # src/kernel：config / session_manager / lock / token / schema / 迁移
├── insight/              # src/domains/insight：可观测性、SLO、指标、探针、dashboard
├── api/                  # src/api 网关层：路由装配、OpenAPI、静态资源、中间件
├── mgmt/                 # src/domains/mgmt：auth/user/org/repo/skill/scene/template/feedback/IM
├── runtime/              # src/domains/runtime：agent/task/pipeline/event/chat/engine/webhook
│   └── im/               # src/domains/runtime/im：渠道适配、卡片渲染、引擎接线、去重/租约
├── arch/                 # 架构约束（R1–R6）
├── atomic/               # 原子切片 / 迁移类
├── js/                   # 前端 node:test 用例（原 tests/frontend 已并入）
├── playwright/           # 手工 E2E 脚本（非 pytest 用例，python 直跑）
├── curl/                 # 手工后端守卫脚本（bash，需 JWT）
└── README.md
```

前端与手工套件不参与 `pytest tests` 收集：

```bash
node tests/api/js/test_chat_recall_464.js          # 单条前端用例
bash tests/api/curl/test_r14_backend_guard.sh <jwt>  # 手工后端守卫
python tests/api/playwright/test_r12_fullscreen_zindex.py  # 手工 E2E
```

## 归属规则

1. 用例名带领域特征词优先（如 `test_obs_*` → insight、`test_agent_*` → runtime、
   `test_skill_*`/`test_scene_*` → mgmt、`test_config*`/`test_mysql_*` → kernel）。
2. 无特征词时按被测模块的 canonical 路径判定（`src.domains.<domain>` / `src.kernel` / `src.api`）。
3. `src/api/*` 只有网关装配类用例留在 `api/`；业务路由用例归对应 domain。

## 新增用例放哪

- 改的是 `src/domains/runtime/**` → `tests/runtime/`
- 改的是 `src/domains/mgmt/**` → `tests/mgmt/`
- 改的是 `src/domains/insight/**` → `tests/insight/`
- 改的是 `src/kernel/**` → `tests/kernel/`
- 跨域契约 / 字段契约 → `tests/contracts/`
- 只涉及路由装配、OpenAPI、静态资源 → `tests/api/`

## 运行方式

单个 domain（推荐，进程隔离、顺序稳定）：

```bash
pytest tests/runtime -q
pytest tests/mgmt -q
```

全部 domain 依次在独立进程运行（顺序稳定，等价于历史平铺布局的稳定性）：

```bash
make test-domains
```

整库一次跑（`pytest tests`）仍可用；注意本仓库部分用例对执行顺序敏感
（`pytest.ini` 已固定 `-p no:randomly`，逐用例 DB 隔离是 P1-B 待改造项），
不同顺序下的失败集合可能与历史平铺布局略有差异。

## 路径约定

用例内定位仓库根目录时，`tests/<domain>/x.py` 需比原平铺布局多一层：

```python
ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
```

`tests/` 自身已由 `conftest.py` 注入 `sys.path`，共享 helper（如 `mock_db`）
可直接裸名 import。

## 对齐规则（2026-11-12 复规）

`tests/` 与 `src/` 一一对应，**不再接受平铺的 `tests/test_*.py`**：

| src | tests |
|-----|-------|
| `src/kernel/**`（含 `persistence/`） | `tests/kernel/**` |
| `src/domains/mgmt/**` | `tests/mgmt/**` |
| `src/domains/runtime/**`（含 `im/`） | `tests/runtime/**（含 im/）` |
| `src/domains/insight/**` | `tests/insight/**` |
| `src/domains/contracts/**` | `tests/contracts/**` |
| `src/api/**` | `tests/api/**` |

例外（不对应单个 src 包）：`arch/`（架构约束与仓级 ratchet）、`atomic/`（迁移原子切片）、
`js/ playwright/ curl/`（前端与手工套件）。新增用例按「被测代码所在包」落到对应目录；
跨域场景用例归到主被测域，并在文件 docstring 写明另一侧的契约来源。

搬移后 `ROOT` 计算比平铺时多一层，写新用例时统一用
`ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))`（域内两层）。

### 唯一模块名（pytest 收集约束）

**不同目录不允许存在同名测试模块**（如 `tests/test_issue_N_x.py` 与 `tests/runtime/test_issue_N_x.py`）。
`tests/` 未使用 `__init__.py`，pytest 按模块名导入，同名模块会相互覆盖并中断整库收集：

```text
ERROR tests/runtime/test_issue_N_x.py
import file mismatch:
imported module 'test_issue_N_x' has this __file__ attribute: .../tests/test_issue_N_x.py
```

搬移用例时**必须删除旧路径副本**（不要保留两份），提交前用整库收集自检：

```bash
python3 -m pytest --collect-only -q tests/ | tail -3   # 期望 0 error
```

### 前端 / 手工套件（也归到 api，因为前端页面与静态资源由 src/api 托管）

| 目录 | 内容 | 运行方式 |
|------|------|----------|
| `tests/api/js/` | 99 个 Node 前端用例（页面纯函数/渲染逻辑） | `node tests/api/js/test_xxx.js` |
| `tests/api/playwright/` | 5 个手工 E2E 脚本（浏览器，非 pytest；conftest 已 collect_ignore） | `python tests/api/playwright/test_r12_fullscreen_zindex.py` |
| `tests/api/curl/` | HTTP 冒烟 shell | `bash tests/api/curl/test_r14_backend_guard.sh <jwt>` |

原 `tests/{js,playwright,curl,atomic}` 已全部并入：`atomic` 的 5 个迁移/入口守卫按被测模块落进
`tests/api/`（它们都直接锁 `src/api/db_setup.py` 与 `src/api/main.py`），JS/playwright/curl 的
相对路径已整体上移一层（`../../src/...` → `../../../src/...`），node 侧 98/98 语法校验通过。

## 已知既有失败（搬迁前就存在，非目录规整引入）

- 之前因“特性未合入”被 skip 的两个模块已全部恢复执行（2026-11-12 移植
  `sync_task_session_token` 与 session_store 的场景解析族）：`test_issue_990_*` 20 passed、
  `test_issue_1753_*` 12 passed，不再有 skip 兜底的模块。
- `tests/arch/test_silent_except_ratchet.py`：静默 except 棘轮（已接入 `lint.yml`）。基线
  `silent_except_baseline.json` 必须与实测**完全相等**，改完静默 except 后跑
  `python scripts/regen_silent_except_baseline.py --write` 让增减落在 diff 上；脚本无
  `--allow-increase` 时会拒绝写入任何增长，即「放宽」必须是一次显式动作。
- `tests/contracts`：2 条 milestone 契约（旧）。
- `tests/mgmt` 域整体失败较多（多为鉴权夹具与外部平台 mock 依赖，非搬迁引入）。
- D105 三条源码守卫（org 哨兵、user_id 列亲和、`_ensure_column` 口径）已于 2026-11-12 修绿；
  `org_id` 列在存量 MySQL 上仍是 INT，`org_id=''` 比较会被强制转 0，语义与 TEXT 哨兵一致，
  全量 TEXT 化留待单独的数据迁移轮次。

## 基线已知失败清单（tests/runtime quarantine）

`tests/runtime` 的既有失败记在 `configs/runtime_quarantine_baseline.json`，由
`scripts/run_runtime_tests.py` 判定（`make test-runtime-baseline`）。判红（exit 1）的条件：

- 失败用例的键不在清单内 → 本次任务新增失败；
- 清单内的键在本次收集范围内不再失败（通过/被跳过/消失）→ 已修复项滞留清单，需收紧；
- 出现收集期错误（模块无法导入，junit 里没有可定位的用例键）→ 环境缺依赖，fail-closed 判红，不入清单；
- 清单存在但不可解析（JSON 损坏、`tests` 不是数组）→ 同样 fail-closed 判红；此时
  `--update-quarantine` 以空清单重建（失败条目即新增，仍须 `--allow-increase`），
  收集期错误下照样拒绝落盘。

滞留只在本次收集到的键范围内判定：只跑子集时（`run_runtime_tests.py tests/runtime/im`），
清单里没跑到的条目既不算滞留，也不会被 `--update-quarantine` 删除——摘要行与输出里的
`unobserved` 给出这批条目的数量。

清单**只允许减少**：`--update-quarantine` 以本次实测失败重建清单，新增条目须显式带
`--allow-increase`，并给新条目写清 `reason` 与 `tracking_issue`——清单是「已知道的债」，
不是「允许新增的额度」。判定按新增集合而非条目总数：一处修复配一处新增会让总数不变，
却已放行全新失败。

清单为空表示快照尚未落盘，此时脚本只跳过「新增/滞留」判定（摘要行 `"initialized":0`）；
收集期错误不依赖清单内容，空清单下同样 exit 1。`--update-quarantine` 在收集期错误下同样
exit 1 且不落盘——缺依赖的采集不完整，不能当成快照。首次初始化：

```bash
python3 scripts/run_runtime_tests.py tests/runtime --update-quarantine --allow-increase
```

清单键由 pytest junitxml 的 `classname` 拼成 `<点号模块路径>::<用例名>`，例如
`tests.runtime.test_a::test_b`——与 pytest CLI 的路径式 nodeid
`tests/runtime/test_a.py::test_b` 不是同一写法；写清单时照抄脚本输出，不要手拼 CLI 形态的 nodeid。

清单按键记账，因此换执行环境（依赖版本、宿主能力）时失败集合会变；出现「新增/滞留」
先核对差异是否来自环境，再按「新增失败 / 滞留 / 收集期错误 / 清单不可解析」的判红条件重新落盘，
并在条目里更新原因。
