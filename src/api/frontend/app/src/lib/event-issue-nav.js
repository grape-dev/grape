// 事件所属需求的导航判定：EventView 取号 + IssuesView 返回落点。
//
// 与后端同口径（events.py 的 nav_scope / nav_issue_id、_issue_number）：
// issue_id 为 `#pr_<n>_<scene>`（PR 订阅伪 id）或 `#0`（非需求事件哨兵）时没有对应
// Issue；用伪 id 里的数字去导航会打开错误的 Issue 详情，所以这里必须先判非 Issue。
export function parseIssueNumber(raw) {
  const text = String(raw == null ? '' : raw)
    .trim()
    .replace(/^#+/, '')
  if (!text || /^pr/i.test(text)) return ''
  const m = text.match(/(\d+)/)
  if (!m) return ''
  return Number(m[1]) > 0 ? m[1] : ''
}

// 后端对任意非 `#0` 的 issue_id 都置 nav_scope='issue' 且 nav_issue_id=issue_id，
// 因此回退前必须对 nav_issue_id 再走一次 parseIssueNumber，PR 伪 id 同样被排除。
export function eventIssueNumber(data) {
  const d = data || {}
  const direct = parseIssueNumber(d.issue_id)
  if (direct) return direct
  return d.nav_scope === 'issue' ? parseIssueNumber(d.nav_issue_id) : ''
}

export const TASK_VIEW_VALUES = ['board', 'list']
export const VIEW_MODE_VALUES = ['mine', 'repo_all']

// 事件页带回来的需求视图上下文（看板/表格、我的/仓库全部）：观测 event 条目 state，
// 命中时供返回需求详情/需求列表恢复原视图；旧条目无字段时返回 null。
export function normalizeTaskViewState(state) {
  const src = state || {}
  const tv = TASK_VIEW_VALUES.indexOf(src.taskView) !== -1 ? src.taskView : null
  const vm = VIEW_MODE_VALUES.indexOf(src.viewMode) !== -1 ? src.viewMode : null
  return { taskView: tv, viewMode: vm }
}

export function taskViewRestoreFromState(state) {
  if (!state || state.view !== 'event') return null
  const normalized = normalizeTaskViewState(state)
  return normalized.taskView || normalized.viewMode ? normalized : null
}

// 返回落点：issue=直达该仓需求详情；task=任务在当前列表→打开任务详情；
// list=无法定位（无 Issue 号 / 无 repo_key / 任务不在列表），调用方须给出可见提示。
export function resolveBackTarget(issueNum, repoKey, taskPresent) {
  const num = String(issueNum == null ? '' : issueNum).replace(/[^0-9]/g, '')
  if (num && String(repoKey == null ? '' : repoKey).trim()) {
    return { action: 'issue', num: num }
  }
  if (taskPresent) return { action: 'task' }
  return { action: 'list' }
}