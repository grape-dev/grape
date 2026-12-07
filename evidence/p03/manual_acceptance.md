# Issue #5490 手工验收记录（AC-1）

- 日期：2026-12-04
- 记录人：Coding Agent（整改轮）
- 环境：开发容器，无 GUI 浏览器；应用以 FastAPI `TestClient` 复跑同一公开端点，
  Vue 面板以源码级行为断言看护。真实浏览器点击清单见文末，供 QA/人工复核签注。

## 验证明细

| 步骤 | 操作 | 预期 | 结果 |
|------|------|------|------|
| 1 | 安装插件 `plug5490-fullchain`，引擎需期望该插件 | 注册表 `status=installed` | 通过（`test_full_chain_desired_then_disable_enable`） |
| 2 | `PUT /api/settings/agent-runtimes/{rid}/desired-plugins {"plugins":[name]}` | 详情 `desired_plugins` 含该插件，整体覆盖幂等 | 通过 |
| 3 | 停用：`PUT /api/plugins/{name}/status {"status":"disabled"}` | 注册表行保留且 `status=disabled`；能力注入链剔除该插件 | 通过 |
| 4 | 启用：`PUT /api/plugins/{name}/status {"status":"installed"}` | 状态可逆；能力注入链恢复该插件 | 通过 |
| 5 | 移除期望：`PUT .../desired-plugins {"plugins":[]}` | 详情 `desired_plugins` 不再含该插件（种子来源除外） | 通过 |
| 6 | 面板口径：已装但 disabled 的期望插件 | 不算缺件，表头不报 `⚠N missing`，pill 不为 `--miss` | 通过（`tests/js/test_issue_5490_plugin_scope.js`） |
| 7 | 面板口径：其它引擎/仓库的全局已装插件 | 不铺进本引擎已装列表、不计入 `plugin_count` | 通过（同上） |
| 8 | 全局注册表行启停 | 行标「全局」，点击开关二次确认后再生效 | 通过（源码断言 + node 行为用例） |
| 9 | 缺件请求安装 | 落队且面板显示排队态；不同 runtime 各自排队不被互相 dedup | 通过（`test_enqueue_dedup_scoped_by_runtime_id`） |

## 复跑命令

```bash
python3 -m pytest tests/mgmt/test_issue_5490_agent_plugin_editing.py \
  tests/mgmt/test_issue_1090_plugin_capability.py -q
node tests/js/test_issue_5490_plugin_scope.js
node tests/js/test_issue_3169_runtime_plugin_panel.js
```

## 真实浏览器点击清单（人工复核签注）

1. 打开引擎详情 → 插件面板，确认已装行展示版本/状态；`disabled` 行显示「已停用」。
2. 点击「＋添加期望插件」→ 选择插件 → 确定；刷新后期望 pill 保留。
3. 对已装插件关闭开关（停用），确认行状态变为「已停用」；重新打开恢复「启用」。
4. 期望中删除某控制台插件（种子来源不可删），刷新后不再出现。
5. 对缺件点击「请求安装」，确认「排队中」徽标出现；重复点击不再重复入队。
6. 对带「全局」徽标的插件点开关，确认弹出「影响所有引擎」二次确认。

复核人：__________　复核日期：__________　结论：__________