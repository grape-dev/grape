# Issue #7688：运行域状态袋与隐式依赖契约化

## 目标

把 runtime 三处无类型状态袋替换为显式 typed state / context 容器，默认参数与
`**extra` 兜底全部删除，错误在边界直接报错，不再被静默吞掉：
构造传入未声明关键字 → `TypeError`（拼错的键不会被丢弃），缺少必需构造字段 →
`TypeError`（必需集见下），读取未声明属性 → `AttributeError`；必需集之外的已声明
字段尚未产出时保持 `None`（渐进式阶段状态，非构造入参）。

| 模块 | 旧通道 | 新契约 |
|------|--------|--------|
| `event_pipeline.py` | 十阶段 `**_pipeline_extra_ns` + `_pipeline_snap(locals())` + 每阶段全 None 默认 | `PipelineState`（slotted，248 字段），十阶段签名 `(state)` |
| `executor.py` | `_ctx` 字典 + `_ro_snap(locals())` + 段函数 `(ctx, **ctx)` + 全 None 默认 | `ExecutionContext`（slotted，104 字段），五段签名 `(ctx)` |
| `a2a_dispatch.py` / `routes/webhook.py` | `a2a_endpoint(..., 93 个默认依赖)` + `_A2A_DISPATCH_PARAMS` + `globals().get()` | `A2ADispatchDeps`（slotted，93 字段），`a2a_endpoint(request, body, user, deps)` |

## 前后签名对比

| 符号 | before | after |
|------|--------|-------|
| `run_pipeline` | `ns = _pipeline_snap(locals())`；`_stage(**ns)` | `state = PipelineState(...)`；`_stage(state)` |
| `_stage_normalize` | `(31 个 None 默认参数, **_pipeline_extra_ns)` → 返回 dict 快照 | `(state: PipelineState)` → 返回 `PipelineState` |
| `_stage_admit[_2/_3]` / `_stage_route` / `_stage_guard` / `_stage_dispatch[_2/_3/_4]` | 同上（41~80 个默认参数 + `**extra`） | `(state: PipelineState)` |
| `_run_once_impl` | `_ctx = {}; _ctx.update(_ro_snap(locals()))`；`_seg(_ctx, **_ctx)` | `ctx = ExecutionContext(...)`；`_seg(ctx)` |
| `_run_once_*` | `(_ctx, 全部字段=None, **_ro_extra_ns)` | `(ctx: ExecutionContext)` |
| `a2a_endpoint`（业务） | `(request, body, user, 93 个依赖=None, **_extra)` | `(request, body, user, deps: A2ADispatchDeps)`（≤15 参数，deps 必填） |
| `webhook.a2a_endpoint`（路由） | `_deps = {n: globals().get(n) for n in _A2A_DISPATCH_PARAMS}` | `_a2a_dispatch_deps()` 显式构造容器并逐次传入 |

## 逐字段迁移规则

1. **跨阶段状态**：任一阶段写入、后续阶段读取的名字 → 对应容器的 slotted 字段。
   字段语义与顺序即原 `locals()` 快照携带的集合，authoritative 清单见
   `PipelineState.__slots__` / `ExecutionContext.__slots__` / `A2ADispatchDeps.__slots__`
   及同名 `__annotations__`（含类型）。
2. **依赖（函数/常量/模块）**：模块级导入/定义的名字不再作为参数，阶段内按模块级解析；
   段内局部导入（如 `timeout_policy as _tp`）与嵌套函数定义保留为局部绑定，并在段尾
   显式写回容器，保证后续阶段仍能读到。
3. **异常/E 变量**：`except ... as e` 等绑定不进入改写集合，避免 `as state.e` 非法语法。
4. **全 None 默认**：全部删除；容器字段未赋值即 `None`，读取不存在的字段直接
   `AttributeError`（容器 `__slots__` 关闭动态字段）；构造时传入未声明的关键字
   由共享 `init_slotted` 校验并抛 `TypeError`。
5. **dev 批次新增依赖**：`dev` 侧 weekly-mys 批次新增的 `A2A_ISSUE_SYNC_ALREADY_HANDED_OFF`
   （Issue #7007 生命周期交棒锚）并入 `A2ADispatchDeps.__slots__`，由路由装配显式传入，
   业务段按容器字段读取。`_duplicate_a2a_original_refs` 同样并入容器，避免 a2a 业务段
   反向导入路由模块。

## 必需字段（构造边界校验）

| 容器 | `__required__` | 依据 |
|------|----------------|------|
| `PipelineState` | `raw_body`、`headers` | `run_pipeline` 的无默认入参；缺一无法归一化 |
| `ExecutionContext` | `invocation_prompt`、`use_session_id` | `_run_once_impl` 的无默认入参；缺一无法启动一次执行 |
| `A2ADispatchDeps` | 全部 `__slots__` | 依赖容器非渐进式状态，路由装配必须显式传入每个依赖 |

`init_slotted(instance, fields, required)` 在构造时同时拒绝未声明键与缺失的必需
字段（均抛 `TypeError`）；必需集之外的字段未赋值即 `None`。

## 门禁与测试

- `scripts/check_pipeline_contract.py`（纳入 `make lint`）：对三模块**整文件**扫描，
  禁止 `_pipeline_snap(` / `_pipeline_extra_ns` / `_ro_snap(` / `_ro_extra_ns` /
  `_ctx.update(` / `_A2A_DISPATCH_PARAMS` / `**extra`，禁止任意函数以 `**kwargs`
  兜底（容器 `__init__` 与 dict 透传包装 `cursor` / `_task_insert_row` 白名单）与
  任意 `locals()`；要求十阶段/五段的**每个**段函数只接收单个无名默认值的
  `state`/`ctx`（多余可选参数、默认值、错误参数名均失败），`a2a_endpoint` 参数 ≤15。
- `tests/runtime/test_pipeline_typed_state_contract.py`：容器构造拼错键抛 `TypeError`、
  缺必需字段抛 `TypeError`、未声明属性显式失败、`typing.get_type_hints` 可反射、
  全部段函数单 state/ctx 且无默认值、旧通道消失。
- `tests/scripts/test_check_pipeline_contract.py`：门禁正反用例（多余可选参数/默认值/
  错误参数名均被拦截）。
- `tests/runtime/test_issue_7268_function_split.py`：迁移到 typed state 契约（阶段顺序、
  短路、行数守卫、注入表删除）。

## 回滚

三个模块的改造按模块独立提交，任一模块可单独回退；旧通道与新容器不并存于同一提交。
