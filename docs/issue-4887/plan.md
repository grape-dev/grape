# Issue #4887 — 方案设计

## 根因
1. `src/domains/mgmt/vcs/base.py::_require_card` 把「端口未绑定」与「端口已绑但平台卡
   候选模块导入失败」都吞成 `None`，统一抛「no assembly layer」，缺端口名/模块名/堆栈。
2. `src/kernel/worker_package.MANIFEST` 未列 `src/api/pipeline_status.py`：
   `domains/runtime/routes/webhook.py::_duplicate_a2a_original_refs` 运行期 import 该模块，
   worker/事件进程报 `No module named 'src.api.pipeline_status'`。
3. A2A 入口在请求期才走到 provider 构造，异常被外层压成 `a2a processing failed` /
   `Unexpected server error`，无归因字段。

## 实现
| 位置 | 改动 |
|------|------|
| `src/kernel/assembly_selfcheck.py`（新增） | 统一装配自检 `check_assembly` + 异常归因 `attribution_for_exception` / `extract_from_message`；模块缺失恒 fail-fast，端口缺失按 `GRAPE_ASSEMBLY_FAIL_FAST` |
| `src/api/server_common.py::init_process_db` | 各进程（main/grape_server/event/worker/insight）DB+端口初始化后执行自检 |
| `src/domains/runtime/routes/webhook.py::a2a_endpoint` | 派发前预检端口/模块；不通过返回 503 `A2A_ASSEMBLY_UNAVAILABLE` 并落 failed 事件（带 failure_info） |
| `src/domains/runtime/routes/webhook.py` 异常路径 | 未捕获异常经 `failure_info_from_exception` 补齐 module/port/first_frame 写入 payload 与响应 |
| `src/domains/mgmt/vcs/base.py::_require_card` | 保留底层异常归因，`PortNotBound` 文案含 provider/端口/模块/首帧 |
| `src/domains/runtime/agents/failure_info.py` | 扩展可选 `module/port/first_frame`；从文案自动提取；`Unexpected server error` → `UpstreamServerError` |
| `src/api/a2a_dispatch.py` + `event_pipeline._fail_event` | 派发异常归因随 `_fail_diag`/failure_info 落终态 |
| `src/kernel/worker_package.py` | MANIFEST 补 `src/api/pipeline_status.py`；打包期 `assert_worker_import_coverage` fail-fast |

## 兼容性
- 不改数据库 schema；`failure_info` 新增字段为可选，旧消费方忽略未知键即可。
- 端口缺失默认 ERROR 上报不退出；关键模块导入缺失恒 fail-fast（可用
  `GRAPE_ASSEMBLY_FAIL_FAST=0` 临时降级端口检查，但不降级模块导入检查）。

## 风险
- 自检过严误伤：A2A 预检只要求 `vcs_cards/vcs_provider` + pipeline_status；正常进程
  均已绑定/可导入，测试环境经 `init_database()` 绑定。
- 归因字段伪造：仅在异常对象或错误文案可提取时写入，未知不填。