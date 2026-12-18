/**
 * Issue #6832：需求中心筛选条件（状态/创建人）按仓库持久化回归（Vue 版）。
 *
 * IssuesView.vue 为单文件组件，沿用 #1740 的源码级断言口径：持久化键与恢复校验、
 * 写入点、视图切换不清空、摘要/清除 UI、zh/en 语言包键与 i18n 缓存版本。
 *
 * 运行：node tests/js/test_issue_6832_filter_persist.js
 */
'use strict'

const test = require('node:test')
const assert = require('node:assert')
const fs = require('node:fs')
const path = require('node:path')

const ROOT = path.resolve(__dirname, '..', '..')
const SRC = fs.readFileSync(
  path.join(ROOT, 'src', 'api', 'frontend', 'app', 'src', 'views', 'IssuesView.vue'),
  'utf8'
)

function blockFrom(marker) {
  const i = SRC.indexOf(marker)
  assert.ok(i > -1, `missing marker ${marker}`)
  const start = SRC.indexOf('{', i)
  let depth = 0
  let out = ''
  for (let j = start; j < SRC.length; j++) {
    const ch = SRC[j]
    out += ch
    if (ch === '{') depth++
    else if (ch === '}') {
      depth--
      if (depth === 0) break
    }
  }
  return out
}

function fnBody(name) {
  return blockFrom('function ' + name + '(')
}

function reads(locale, key) {
  return JSON.parse(
    fs.readFileSync(path.join(ROOT, 'src', 'api', 'frontend', 'shell', 'locales', locale, 'tasks.json'), 'utf8')
  )[key]
}

test('T1 按仓库键 task_filter_<owner/repo>，无仓库回落 all', () => {
  assert.match(SRC, /const FILTER_PREF_PREFIX = 'task_filter_'/, '缺少筛选持久化键前缀')
  const body = fnBody('filterPrefKey')
  assert.match(body, /FILTER_PREF_PREFIX \+ \(repo \? repo\.fullName : 'all'\)/, '筛选键未按仓库拼接')
})

test('T2 loadFilters 从 localStorage 恢复并校验状态/创建人', () => {
  const body = fnBody('loadFilters')
  assert.match(body, /localStorage\.getItem\(filterPrefKey\(\)\)/, '未按仓库键读取筛选')
  assert.match(body, /statusOpts\.value\.map\(\(o\) => o\.k\)/, '状态值未按可选项集合校验')
  assert.match(body, /filterCreators\.has\(a\)/, '创建人未按选项快照校验')
  assert.match(body, /filterStatuses\.value =/, '未恢复状态筛选')
  assert.match(body, /filterAssignees\.value =/, '未恢复创建人筛选')
})

test('T3 saveFilters 落盘 statuses/assignees/creators', () => {
  const body = fnBody('saveFilters')
  assert.match(body, /setItem\(\s*filterPrefKey\(\)/, '未按仓库键写入筛选')
  assert.match(body, /statuses: filterStatuses\.value\.slice\(\)/, '未持久化状态筛选')
  assert.match(body, /assignees: filterAssignees\.value\.slice\(\)/, '未持久化创建人筛选')
  assert.match(body, /creators: \[\.\.\.filterCreators\]/, '未持久化创建人选项快照（恢复校验依据）')
})

test('T4 所有筛选变更/清除都落盘', () => {
  for (const name of [
    'toggleFilterStatus',
    'toggleFilterAssignee',
    'clearAssigneeFilter',
    'clearStatusFilter',
    'clearAllFilters',
  ]) {
    assert.match(fnBody(name), /saveFilters\(\)/, `${name} 未持久化筛选`)
  }
})

test('T5 switchViewMode 保留筛选口径（不再清空）', () => {
  const body = fnBody('switchViewMode')
  assert.match(body, /saveViewMode\(mode\)/, '视图模式持久化回归（#1740）')
  assert.ok(!/filterStatuses\.value = \[\]/.test(body), 'switchViewMode 仍在清空状态筛选')
  assert.ok(!/filterAssignees\.value = \[\]/.test(body), 'switchViewMode 仍在清空创建人筛选')
  assert.match(body, /loadTasks\(\)/, '切换视图后未重新加载')
})

test('T6 onMounted 首屏 loadTasks 之前恢复筛选', () => {
  const body = blockFrom('onMounted(function () {')
  const restoreAt = body.indexOf('loadFilters()')
  const loadAt = body.indexOf('loadTasks()')
  assert.ok(restoreAt > -1, 'onMounted 未恢复筛选')
  assert.ok(loadAt > -1, 'onMounted 未加载任务')
  assert.ok(restoreAt < loadAt, '筛选恢复必须早于首次 loadTasks（保证服务端过滤口径）')
})

test('T7 筛选生效展示摘要并支持一键清除', () => {
  assert.match(SRC, /const filterSummary = computed/, '缺少筛选摘要')
  assert.match(SRC, /isk-filter-chip/, '模板缺少筛选摘要胶囊')
  assert.match(SRC, /@click="clearAllFilters"/, '摘要未绑定一键清除')
  assert.match(SRC, /t\('filter_summary'/, '摘要文案未走语言包')
  assert.match(SRC, /t\('filter_clear'\)/, '清除按钮文案未走语言包')
})

test('T8 zh/en 语言包齐备且 i18n 缓存版本已 bump', () => {
  for (const key of ['filter_summary', 'filter_clear']) {
    assert.ok(reads('zh', key), `zh/tasks.json 缺 ${key}`)
    assert.ok(reads('en', key), `en/tasks.json 缺 ${key}`)
  }
  const html = fs.readFileSync(path.join(ROOT, 'src', 'api', 'frontend', 'shell', 'index.html'), 'utf8')
  const m = html.match(/__I18N_CACHE_VER__='(\d+)'/)
  assert.ok(m, 'index.html 应有 __I18N_CACHE_VER__')
  assert.ok(Number(m[1]) >= 200, '新增语言包键后缓存版本应 ≥200，当前 ' + m[1])
})
test('T9 首屏数据到齐后对账：丢弃结果中不存在的已恢复创建人并重拉', () => {
  const loadBody = fnBody('loadFilters')
  assert.match(loadBody, /reconcilePending = filterAssignees\.value\.length > 0/, '恢复创建人后未标记待对账')

  const body = fnBody('reconcileRestoredFilters')
  assert.match(body, /if \(!reconcilePending\) return/, '对账未按待对账标记短路')
  assert.match(body, /new Set\(tasks\.value\.map\(\(tk\) => cardOwner\(tk\)\)/, '对账未以当前结果集为准')
  assert.match(body, /kept = filterAssignees\.value\.filter\(\(a\) => present\.has\(a\)\)/, '对账未丢弃结果中不存在的创建人')
  assert.match(body, /saveFilters\(\)/, '对账后未落盘')
  assert.match(body, /if \(repoOf\(\)\) resetAndLoad\(\)/, '对账丢弃后未重拉')

  assert.match(fnBody('loadTasks'), /reconcileRestoredFilters\(\)/, '列表首拉后未对账')
  assert.match(blockFrom('function commitBoardRound('), /reconcileRestoredFilters\(\)/, '看板整刷收敛后未对账')
})
