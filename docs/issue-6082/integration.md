# Issue #6082 接入契约与消费方改动清单

## 结论：落盘点与 artifact 路由都不在本仓

本仓（`grape`）是**平台服务端 API** 与 runtime 域实现；「run 落盘 / `runs/<id>/` /
artifact 接口」都在**任务编排运行时（vod 服务）**内——与 Issue #5217（run stage meta）、
#5928（run 阶段日志）同一接入边界。本分支机械核对（可复现）：

```bash
grep -rn "api/vod" src/                       # 无生产者/路由
grep -rn "runs/<id>\|01_clean\|input.json" src/ # 无 run 目录落盘生产者
grep -n "APIRouter(prefix" src/domains/runtime/routes/runs.py
# → APIRouter(prefix="/api/runs")：这是平台 task 反查（run_id → agent_tasks/takeover），
#   不是 vod run 状态/artifact 端点，无 task_dir/input.json
```

因此本 PR 的交付物是**唯一共享实现 + 接入契约 + run 级回归**，由 vod 服务在 run 落盘与
artifact 接口内复用；不在本仓新增 `/api/runs/{run_id}/artifact` 路由（无数据源且会把既有
契约漂移吞进基线，理由同 #5928「为什么不在本仓新增公开路由」）。

> **跨仓交付声明（不夸大本 PR 效力）**：本 PR 交付共享组件 + 接入契约 + 本仓回归，
> **不等于修复 #6082 生产缺陷**。vod 侧的「落盘登记 / artifact 路由取回 / 收据读 meta」
> 三处接入属另一个仓库，由 Issue #6082 继续跟踪；vod 侧接入 PR 合入并部署、按下方
> 「vod 侧验收」取证后，才可宣称生产已修复。本 PR 的合并说明与 Issue 评论均按此口径。

## 公开契约（只依赖 `__all__` 列出的符号）

```python
from src.domains.runtime.engine.run_input_artifact import (
    INPUT_STAGE, INPUT_PATH, RUN_META_FILE, ARTIFACT_MANIFEST_FILE,
    FIELD_INPUT_HASH, FIELD_INPUT_STAGE, FIELD_INPUT_PATH, FIELD_UPDATED_AT,
    register_input_artifact, resolve_artifact, read_artifact, list_artifacts,
    verify_input_integrity, build_input_integrity_receipt,
    compute_input_hash, sha256_bytes, sha256_file,
    RunInputMissing, RunArtifactNotFound, RunArtifactPathNotAllowed,
    RunArtifactManifestInvalid,
)
```

### 落盘：`register_input_artifact(run_dir, *, stage="input", path="input.json", source="input.json", now=None, extra_meta=None)`

run 写完 `input.json` 后调用一次。返回登记记录：

```json
{
  "stage": "input", "path": "input.json", "source": "input.json",
  "sha256": "<64 hex>", "size": 1234,
  "content_type": "application/json", "registered_at": "2026-12-05T..."
}
```

写侧效果：

- `<run_dir>/meta.json` 回填 `input_hash` / `input_stage` / `input_path` / `input_source` /
  `input_size` / `input_registered_at` / `updated_at`（其余旧字段保留）；
- `<run_dir>/artifacts.json` 幂等 upsert 一条 `(stage,path)` 记录；
- 源文件缺失 → `RunInputMissing`（fail-closed，不写空 hash）。

### artifact 取回：`resolve_artifact(run_dir, stage, path)` / `read_artifact(...)`

```json
{
  "stage": "input", "path": "input.json", "source": "input.json",
  "sha256": "<登记时 hash>", "actual_sha256": "<现场重算>", "hash_match": true,
  "size": 1234, "content_type": "application/json", "text": "{\"rows\":[...]}\n", "bytes": 1234
}
```

- 未登记 → `RunArtifactNotFound`（`code="artifact_not_found"`，`available` 列出可用
  `stage/path`）→ 路由映射 404；
- `stage`/`path` 越界 → `RunArtifactPathNotAllowed`（`code="artifact_path_not_allowed"`）→ 400；
- `hash_match=false` 表示登记后源文件被替换（取回仍返回内容，但消费方必须按篡改处理）。

### 独立核验 / 收据：`verify_input_integrity` / `build_input_integrity_receipt`

```json
{
  "item": "upstream_untampered",
  "verifiable": true,
  "match": true,
  "expected": "<meta.input_hash>",
  "actual": "<重算 hash>",
  "code": "ok",
  "warning": ""
}
```

**核验对象优先级（登记口径 = 核验口径）**：

1. 显式 `artifact_bytes`（下游通过 artifact 接口取回的内容）——用该字节重算，`source=artifact`；
2. 否则取 `meta.input_source`（登记时写入的源文件相对路径），经 `_resolve_within` 安全解析后重算；
3. 存量 run 无 `meta.input_source` 字段时，缺省回退 `<run_dir>/input.json`。

> 已登记 `meta.input_source` 越界/非法时按不可验处理，**不**退回 `input.json`，避免登记口径与
> 核验口径漂移；失败 `code`/`warning` 按真实原因区分（已登记 source 缺失/非法不谎报 `input.json` 缺失）。

| 场景 | 结果 |
|------|------|
| `meta.input_hash` 非空且重算一致 | `verifiable=true, match=true, code=ok` |
| `meta.input_hash` 为空（存量 run） | `verifiable=false, match=false, code=input_hash_missing, warning=...` |
| `artifact_bytes` 提供（下游取回内容） | 用该字节重算，`source=artifact`（真正独立核验） |
| `meta.input_source` 已登记且文件存在 | 以该 source 重算（登记口径 = 核验口径） |
| `meta.input_source` 缺省（存量 run） | 回退 `<run_dir>/input.json` 重算 |
| 已登记 `meta.input_source` 文件缺失 | `verifiable=false, code=input_source_missing, warning=...` |
| 已登记 `meta.input_source` 越界/非法 | `verifiable=false, code=input_source_invalid, warning=...` |
| 未登记 source 且磁盘 `input.json` 缺失 | `verifiable=false, code=input_missing, warning=...` |
| 重算不一致 | `verifiable=true, match=false, code=input_hash_mismatch, warning=...` |

`build_input_integrity_receipt` 在不可验/不一致时 `log.warning`；收据**不得**把
`verifiable=false` 当通过。

## 消费方改动清单（vod 运行时仓库）

| # | 改动点（按职责定位） | 改动 |
|---|----------------------|------|
| 1 | run 落盘（写 `runs/<id>/input.json` 的同一收尾阶段） | 落盘成功后调用 `register_input_artifact(task_dir)`；登记失败按落盘失败处理（fail-closed），不得继续生成「可验」收据。 |
| 2 | artifact 接口（按 stage+path 取回） | 用 `resolve_artifact` / `read_artifact` 取代「直接读 stage 目录」；`RunArtifactNotFound` → 404 `artifact_not_found`（带 `available`），`RunArtifactPathNotAllowed` → 400 `artifact_path_not_allowed`。 |
| 3 | `GET /api/vod/runs/{id}` 组装 meta | 透出 `input_hash`（及可选 `input_stage/input_path/input_size`）；meta 读取必须经 `read_json`/现有原子写口径，避免半写。 |
| 4 | 鉴权 / 作用域 | 复用既有 run 状态端点鉴权与 repo 作用域（`get_current_user_or_api_key` + `run_not_found`），不新造 run 级 code。 |
| 5 | 并发 | 复用 `register_input_artifact` 内置进程内 path 锁 + best-effort `fcntl`；vod 若已有 run 级锁可叠加。 |

### 路由映射示例（vod 侧照抄可执行；`_resolve_run` 为 vod 既有符号）

```python
from fastapi import Depends, HTTPException
from src.domains.runtime.engine.run_input_artifact import (
    resolve_artifact, read_artifact,
    RunArtifactNotFound, RunArtifactPathNotAllowed)

@router.get("/{run_id}/artifact", operation_id="vod_run_artifact")
def get_run_artifact(run_id: str, stage: str, path: str,
                     user: dict = Depends(get_current_user_or_api_key)):
    run = _resolve_run(run_id, user)          # vod 既有：run→task_dir + repo 作用域 + 404 run_not_found
    try:
        rec = resolve_artifact(run.task_dir, stage, path)
        body = read_artifact(run.task_dir, stage, path)
    except RunArtifactPathNotAllowed as e:
        raise HTTPException(400, detail={"code": e.code, "message": str(e)})
    except RunArtifactNotFound as e:
        raise HTTPException(404, detail={"code": e.code, "message": str(e),
                                         "available": e.available})
    return {"run_id": run_id, "repo_key": run.repo_key,
            "issue_number": run.issue_number, **body}
```

> `router` / `get_current_user_or_api_key` / `_resolve_run` 均为 vod 仓既有符号，本仓不导出。

## 消费方改动清单（grape-skills / clean-persist，Out of Scope）

服务端契约落地后，clean_persist 收据「上游零篡改」改为：

1. 通过 artifact 接口取回 `stage=input, path=input.json` 的内容；
2. 用 `verify_input_integrity(task_dir, artifact_bytes=<取回内容>)` 或等价 sha256 重算，
   与 `meta.input_hash` 比对；
3. `verifiable=false` / `match=false` 时在收据显式标记「不可验/不一致」并告警，
   不得当通过。

## vod 侧验收（跨仓，由 Issue #6082 跟踪）

1. 新 run 落盘后，`runs/<id>/meta.json` 含非空 `input_hash`，`artifacts.json` 含
   `input/input.json` 记录；
2. artifact 接口 `stage=input&path=input.json` 返回 200（登记前 404 `artifact_not_found`）；
3. 下游以取回内容重算 sha256 == `meta.input_hash`；
4. 删除 `meta.input_hash`（模拟存量 run）→ 收据 `verifiable=false` + 告警；
5. 篡改 `input.json` → 重算不一致暴露 `input_hash_mismatch`。