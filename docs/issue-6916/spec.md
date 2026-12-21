# Issue #6916 需求文档

## 目标
工作台「市场 → 技能」在浏览器标签页失焦一段时间后切回时，保持当前页面、二级页签与未提交的上传草稿，不因非用户操作被重置到技能默认页。

## 现状与根因
- `src/api/frontend/shell/js/app.js` 的 `visibilitychange` 处理器在隐藏超过阈值（60s）后切回时执行 `app.nav(_baseView, _currentParam)`，其中 `_baseView = _currentView.split(':')[0]`。
- 技能页把视图记为 `skills:<tab>`（如 `skills:user`），`split(':')` 丢掉页签后 `nav('skills')` 重新挂载 `SkillsView`，组件内 `tab`、`showUpload`、`uploadForm` 等状态随之重建。
- 现有编辑态保护仅覆盖 `_dashboardEditing` / `_chatEditing`。

## 范围
### In Scope
- 失焦恢复不再对技能视图强制重渲染，保留 `skills:<tab>` 所在页签。
- 技能页草稿（页签、上传表单字段、上传阶段）内存优先、`sessionStorage` 兜底保留与回填。
- 其余视图（`scene-market:official`、`plugins:<tab>` 等）仍以一级视图名 `split(':')[0]` 作为 nav 目标，避免 nav 无匹配分支停留在加载态。

### Out of Scope
- 技能市场数据契约、技能分发与版本一致性。
- 整体路由框架重构。

## 验收标准
- [ ] 切走 ≥3 分钟切回，「添加技能」页面不重置，表单内容与进度完整保留。
- [ ] 官方/仓库/个人技能子页签在恢复后保持原页签，不闪回默认页。
- [ ] 数据刷新时本地草稿优先回填，不静默覆盖。
- [ ] 前端测试通过，并补充覆盖本场景的用例。