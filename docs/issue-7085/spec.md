# Spec: Issue #7085 — A2A 交办 context 尾句按目标场景选择模板

## 目标
A2A 交办 context 的尾句由目标场景显式声明的模板决定，提供默认模板与案例测评类模板，
未声明/未命中时回退默认，保证存量场景尾句不变。模板变化不得改变同源交办的去重判定。

## 范围
- 声明入口（场景配置）：
  - `PUT/GET /api/scenes/{scene_id}/advanced-options` 读写 `a2a_tail_template`、`evaluation_type`；
  - issue 节点 `evaluation_type` 随 create/update 场景落库；
  - `GET /api/scenes/{scene_id}`（scenes detail）回读声明，承接 agent 可直接读取；
    `custom_fields` 可能含密钥，不回显。
- 尾句生成落点：平台构造交办尾句的两条路径——需求中心 `issues/{id}/handoff` 与
  webhook 跨流水线移交的空 context 兜底。上游技能自带 context 时平台不改写其业务正文。
- 尾句解析集中在 `src/kernel/handoff_instruction.py`：`advanced_options` 声明优先，
  其次目标场景 issue 节点声明；其余节点不参与。
- `src/kernel/a2a_context.py` 计算 `ctx:` 摘要前剥离模板尾段，业务正文相同的交办稳定去重。
- 默认（开发类确认 Spec / 复盘类复核既有产出 / 无法判定回退）行为不变。

## 验收
- 案例测评类场景尾句为 `请完成三查门控并下发执行动作单 / A2A coding`。
- 未声明模板的存量场景沿用现有默认尾句。
- 高级选项保存后 `get_pipeline_config` 立即反映新声明（进程缓存失效）。
- 旧客户端不带新字段的全量保存不会抹掉既有声明；显式空串清除声明。
- 同一业务正文在不同模板下得到相同 `a2a_context_key`。