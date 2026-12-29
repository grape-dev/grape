# Issue #7698 — 实现方案

## 实现路径
1. 模板：在引导页 hero 副标题下方新增 `userinfo` 大按钮（loading 时禁用），并在
   `teleport to="body"` 内新增居中模态框（遮罩点击/关闭按钮可关闭，内容区可滚动）。
2. 脚本：新增局部状态 `userinfoOpen` / `userinfoLoading` / `userinfoResult` /
   `userinfoError` 与 `fetchUserinfo` / `closeUserinfo`；复用 `G.API.get('/auth/me')`，
   成功用 `JSON.stringify(data, null, 2)` 展示，失败拼接 `HTTP <status>: <message>`。
3. 样式：在同文件 scoped 样式中新增 `ob-userinfo-*` 独立类名，不触碰既有类名。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 请求通道 | `G.API.get('/auth/me')` | 复用既有封装，自动携带登录态 |
| 展示形态 | 居中模态框 + 可滚动 `pre` | 满足完整 JSON 展示与可读性要求 |
| 错误展示 | 弹窗内展示状态码与消息 | 明确反馈，不静默 |
| 代码组织 | 单文件集中 | 临时测试入口，便于后续整块删除 |

## 影响面
- `src/api/frontend/app/src/views/OnboardingView.vue`（唯一业务改动）
- `src/api/frontend/shell/index.html` 与前端 chunk 源指纹冻结表（缓存键随源变更抬档）
- `tests/js/test_issue_7698_userinfo_button.js`（回归断言）