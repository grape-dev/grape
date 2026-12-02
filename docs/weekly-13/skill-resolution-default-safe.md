# 技能按名解析「默认安全」收口（weekly-13）

## 背景

同名技能在 skill 表里允许三档并存（`UNIQUE(skill_name, scope, owner_id)`：official / repo / user）。
`resolve_skill_id` 早期按 Issue #367 定为 user → repo → official 且 `allow_user` 默认 **True**，
于是仓库级场景只要按名字解析节点技能，就可能被某人的同名个人副本静默顶掉：配置看着绑的是
仓库版/官方版，实际执行的是个人版，改仓库版不生效。

Issue #3789 / #4040 已经把**场景通道**逐点改成 `allow_user=False`（skill_id 权威 + 名字降级只认
repo→official + 任务行落 `skill_allow_user` 并在 claim 物化沿用）。但默认值仍是 True——
新写的调用点只要忘了传，同一类 bug 就复活（#4040 之后所有防护都是「逐点显式传参」型，不是结构性防护）。

## 本次改动

1. `resolve_skill_id` 默认 `allow_user=False`；个人档必须显式开启。
   个人上下文两处显式 `allow_user=True`：`kernel/session_manager.py`（chat/agent 会话，#367 语义保留）、
   `mgmt/routes/skills.py`（用户自助按名查自己技能，#630 接口契约）。
2. `agent_tasks.skill_allow_user` 缺列/无值时的缺省口径由 True 收为 **False**
   （`engine/service.task_skill_allow_user`）。历史行依旧由 DDL `DEFAULT 1` 读成 True，不受影响。
3. 展示层与派发层同口径：`api/skill_display.py` 三个入口增加 `allow_user`（默认 False），
   user 档仅在显式开启时参与回退；`scenes.py` / `dashboard.py` 两处节点展示显式传 False。
   这修的是 #980 之后残留的「执行绑 repo 档、列表显示个人档名字」。

## 结构性防护

新增 `tests/mgmt/test_skill_priority_default_safe.py`：

- **AST 门禁**：`src/` 下任何 `resolve_skill_id` / `resolve_skill_dispatch` /
  `build_skill_display_map` / `resolve_skill_display_name` / `resolve_node_skill_display`
  调用，只要带 `user_id` 就必须显式声明 `allow_user`——漏传即红灯，不再靠人肉记忆。
- **行为用例**：三档同名默认命中 repo、显式 True 回到 personal；个人档独占名字默认解析为 0；
  展示层默认不为节点显示个人档 display_name；任务口径缺省值 False。

## 影响面

| 通道 | 改动前默认 | 改动后 | 行为变化 |
|------|-----------|--------|----------|
| 场景派发 / A2A / PR 订阅 / VOD / autopilot / scene_precheck / db_setup / 迁移 | 已显式 False | 不变 | 无 |
| claim 物化（任务行口径） | 缺列 = True | 缺列 = False | 仅「列缺失/值为空」的极少数任务由可能命中个人档转为只认 repo→official |
| chat / agent 会话（session_manager） | 隐式 True | 显式 True | 无 |
| `GET /api/skills/by-id/{name}` | 隐式 True | 显式 True | 无 |
| 场景列表 / dashboard 节点展示（无 skill_id 的老节点） | 回退链含 user 档 | 回退链不含 user 档 | 显示名改为与实际派发一致的 repo/official 档 |

## 兼容性说明

- **显式 skill_id 一律不受影响**：三档同名下节点/任务上存的 skill_id 仍是权威，改动只影响「没有 skill_id、
  必须按名字猜」的降级路径。
- 老场景（节点仅名字、无 skill_id）在场景/自动化通道里若此前命中的是个人档，改动后会改为命中 repo/official；
  这正是修复目标；若仓库根本没有 repo/official 档，则解析为 0，由既有 scope 门禁 + 内置包兜底处理
  （#657 行为不变，相关用例全绿）。
- 未做数据迁移：`agent_tasks` 存量行的 `skill_allow_user=1` 保持原义（历史 chat 类任务本就应个人优先）。

## 验证

- 新增套件 9 用例 + `#367 / #4040 / #980 / #979 / #287 / #3914 / user_db` 相关套件全绿；
- 对照组（改动前基线 worktree）跑同一批用例，失败集合逐条 diff = 空（无新增红灯）；
- `scripts/check-arch.py` PASS（无新增模块级环）。