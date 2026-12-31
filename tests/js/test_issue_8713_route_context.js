/*
 * Issue #8713 — 需求与事件详情 URL 路由及面包屑上下文回归。
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');
const APP_SRC = path.join(ROOT, 'src/api/frontend/app/src');
const DL = require(path.join(SHELL, 'js/deeplink.js'));
const NAV = path.join(APP_SRC, 'lib/event-issue-nav.js');
const EVENT_VIEW = fs.readFileSync(path.join(APP_SRC, 'views/EventView.vue'), 'utf8');
const ISSUES_VIEW = fs.readFileSync(path.join(APP_SRC, 'views/IssuesView.vue'), 'utf8');
const APP_JS = fs.readFileSync(path.join(SHELL, 'js/app.js'), 'utf8');
const I18N_JS = fs.readFileSync(path.join(SHELL, 'js/i18n.js'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function fnBody(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'missing function ' + name);
  const braceStart = src.indexOf('{', src.indexOf(')', start));
  let depth = 0;
  for (let i = braceStart; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('unbalanced function ' + name);
}

async function main() {
  check('parseHashIssue 解析 #event/<seq>?issue=<n>', function () {
    assert.strictEqual(DL.parseHashIssue('#event/362107?issue=8713'), '8713');
    assert.strictEqual(DL.parseHashIssue('#event/12?issue=42&tab=log'), '42');
    assert.strictEqual(DL.parseHashIssue('#tasks/12?issue=7'), '7');
  });

  check('parseHashIssue 无 context / 非法值返回空串', function () {
    assert.strictEqual(DL.parseHashIssue('#event/362107'), '');
    assert.strictEqual(DL.parseHashIssue('#event/362107?foo=1'), '');
    assert.strictEqual(DL.parseHashIssue('#event/362107?issue='), '');
    assert.strictEqual(DL.parseHashIssue('#event/362107?issue=abc'), '');
    assert.strictEqual(DL.parseHashIssue('#event/362107?issue=12abc'), '');
    assert.strictEqual(DL.parseHashIssue(''), '');
    assert.strictEqual(DL.parseHashIssue(null), '');
  });

  check('app.js _parseHashIssue 复用共享解析实现', function () {
    const body = fnBody(APP_JS, '_parseHashIssue');
    assert.match(body, /GrapeDeepLink/, '应委托 GrapeDeepLink');
    assert.match(body, /parseHashIssue/, '应调用共享 parseHashIssue');
    assert.doesNotMatch(body, /issue=\(/, '不应在 app.js 重复维护正则');
  });

  check('i18n.js 复用共享解析实现', function () {
    assert.match(I18N_JS, /GrapeDeepLink\.parseHashIssue/, '应调用共享解析');
    assert.doesNotMatch(I18N_JS, /slice\(qi \+ 1\)\.match\(/, '不应在 i18n.js 重复维护正则');
  });

  const nav = await import(pathToFileURL(NAV).href);

  check('taskViewRestoreFromState 仅接受合法 event 视图上下文', function () {
    assert.deepStrictEqual(nav.taskViewRestoreFromState({ view: 'event', taskView: 'board', viewMode: 'mine' }),
      { taskView: 'board', viewMode: 'mine' });
    assert.deepStrictEqual(nav.taskViewRestoreFromState({ view: 'event', taskView: 'list', viewMode: 'repo_all' }),
      { taskView: 'list', viewMode: 'repo_all' });
    assert.deepStrictEqual(nav.taskViewRestoreFromState({ view: 'event', taskView: 'board' }),
      { taskView: 'board', viewMode: null });
    assert.deepStrictEqual(nav.taskViewRestoreFromState({ view: 'event', viewMode: 'repo_all' }),
      { taskView: null, viewMode: 'repo_all' });
  });

  check('taskViewRestoreFromState 非法值/旧条目回落 null', function () {
    assert.strictEqual(nav.taskViewRestoreFromState({ view: 'tasks', taskView: 'board', viewMode: 'mine' }), null);
    assert.strictEqual(nav.taskViewRestoreFromState({ view: 'event' }), null);
    assert.strictEqual(nav.taskViewRestoreFromState({ view: 'event', taskView: 'grid', viewMode: 'all' }), null);
    assert.strictEqual(nav.taskViewRestoreFromState({ view: 'event', taskView: 'weird' }), null);
    assert.strictEqual(nav.taskViewRestoreFromState(null), null);
    assert.strictEqual(nav.taskViewRestoreFromState(undefined), null);
    assert.deepStrictEqual(nav.taskViewRestoreFromState({ view: 'event', taskView: 'weird', viewMode: 'mine' }),
      { taskView: null, viewMode: 'mine' });
  });

  check('EventView 面包屑：route 优先 / trail 保留来源 / 单开用事件所属需求兜底', function () {
    const crumb = fnBody(EVENT_VIEW, 'readRouteIssueNum');
    assert.match(crumb, /GrapeDeepLink/, '路由 issue 应来自共享解析');
    assert.match(crumb, /parseHashIssue/, '应调用 parseHashIssue');
    const hasTrail = EVENT_VIEW.slice(EVENT_VIEW.indexOf('const hasTrailCtx'), EVENT_VIEW.indexOf('const crumbIssueNum'));
    assert.match(hasTrail, /entry\.view !== 'event'/, 'trail 判定应忽略事件自身条目');
    const block = EVENT_VIEW.slice(EVENT_VIEW.indexOf('const crumbIssueNum'), EVENT_VIEW.indexOf('const crumbRepoKey'));
    const routeAt = block.indexOf('readRouteIssueNum()');
    const trailAt = block.indexOf('hasTrailCtx.value');
    const fallbackAt = block.indexOf('eventIssueNumber(data.value)');
    assert.ok(routeAt > 0 && trailAt > routeAt && fallbackAt > trailAt,
      '顺序必须为 route → trail → 事件所属需求兜底');
    assert.match(block, /if \(route\) return route/);
    assert.match(block, /if \(hasTrailCtx\.value\) return ''/);
  });

  check('EventView 面包屑：需求入口与返回需求详情保留上下文', function () {
    assert.match(EVENT_VIEW, /const showTaskCrumbs = computed\(\(\) => !!backToTask\.value \|\| !!\(crumbIssueNum\.value && crumbRepoKey\.value\)\)/);
    assert.match(EVENT_VIEW, /onClick: goTaskBoard/);
    assert.match(EVENT_VIEW, /onClick: goBackToTask/);
    const board = fnBody(EVENT_VIEW, 'goTaskBoard');
    assert.match(board, /_taskReturnView \|\| currentEventTaskRestore\(\) \|\| null/);
    assert.match(board, /_pendingTaskViewRestore = restore \|\| null/);
    assert.match(board, /nav\('tasks', undefined, restore \? \{ taskView: restore\.taskView, viewMode: restore\.viewMode \} : undefined\)/);
    const back = fnBody(EVENT_VIEW, 'goBackToTask');
    assert.match(back, /currentEventTaskRestore\(\)/);
    assert.match(back, /_pendingTaskViewRestore = restore/);
    assert.match(back, /G\.app\.nav\('tasks', issueNum/);
  });

  check('EventView 事件切换 hash 保留 ?issue 并保留事件 history.state', function () {
    const navEvent = fnBody(EVENT_VIEW, 'navEvent');
    assert.match(navEvent, /readRouteIssueNum\(\)/);
    assert.match(navEvent, /'#event\/' \+ seq \+ \(issueCtx \? '\?issue=' \+ encodeURIComponent\(issueCtx\) : ''\)/);
    assert.match(navEvent, /st && st\.view === 'event'/);
    assert.match(navEvent, /Object\.assign\(\{\}, st, \{ param: String\(seq\), seq: null, issue: issueCtx \|\| null \}\)/);
  });

  check('IssuesView 中键打开不污染当前页历史', function () {
    assert.match(ISSUES_VIEW, /@auxclick\.middle="openDetailFromBoard\(tk, \$event\)"/);
    const open = fnBody(ISSUES_VIEW, 'openDetailFromBoard');
    const branch = open.slice(0, open.indexOf('detailView.value = tk'));
    assert.match(branch, /ev\.type === 'auxclick'/);
    assert.match(branch, /ev\.ctrlKey \|\| ev\.metaKey \|\| ev\.shiftKey/);
    assert.match(branch, /openDetailInNewTab\(tk\)/);
    assert.match(branch, /return/);
    const newTab = fnBody(ISSUES_VIEW, 'openDetailInNewTab');
    assert.match(newTab, /G\.window\.open/);
    assert.match(newTab, /'#tasks\/'/);
    assert.doesNotMatch(newTab, /pushState|pushDetailHistory/, '新标签打开不应写入当前页历史');
  });

  check('IssuesView 详情深链 #tasks/<n> 写入视图上下文并处理失败', function () {
    const push = fnBody(ISSUES_VIEW, 'pushDetailHistory');
    assert.match(push, /const hash = '#tasks\/' \+ encodeURIComponent\(num\)/);
    assert.match(push, /view: 'tasks'/);
    assert.match(push, /param: num/);
    assert.match(push, /taskView: taskView\.value/);
    assert.match(push, /viewMode: viewMode\.value/);
    assert.match(push, /console\.warn/, 'history 写入失败应记录日志');
    assert.match(push, /pushState\(/, '详情打开应入栈以便后退');
  });

  check('IssuesView 关闭详情同步 URL 并保留视图上下文/日志', function () {
    const sync = fnBody(ISSUES_VIEW, 'syncDetailUrlOnClose');
    assert.match(sync, /history\.back\(\)/);
    assert.match(sync, /taskView: taskView\.value/);
    assert.match(sync, /viewMode: viewMode\.value/);
    assert.match(sync, /console\.warn/);
    const close = fnBody(ISSUES_VIEW, 'closeDetail');
    assert.match(close, /syncDetailUrlOnClose\(\)/);
    assert.match(close, /opts && opts\.silent === true/);
  });

  check('IssuesView 冷启动详情恢复校验非法值，默认回落看板', function () {
    assert.match(ISSUES_VIEW, /const taskView = ref\('board'\)/);
    const mounted = ISSUES_VIEW.slice(ISSUES_VIEW.indexOf('onMounted(function ()'));
    assert.match(mounted, /normalizeTaskViewState\(hs\)/);
    assert.match(mounted, /normalizeTaskViewState\(restore\)/);
    assert.match(mounted, /const restoreView = restoreNorm\.taskView \|\| 'board'/);
    const bridge = ISSUES_VIEW.slice(ISSUES_VIEW.indexOf('G.window._backToTaskDetail = function'), ISSUES_VIEW.indexOf('G.window._jumpToNodeEvent'));
    assert.match(bridge, /taskViewRestoreFromState\(G\.window\.history && G\.window\.history\.state\)/);
  });

  check('app.js _pushHistory 维护 #tasks/<n> 与 #event/<seq>?issue=<n> 契约', function () {
    const push = fnBody(APP_JS, '_pushHistory');
    assert.match(push, /'#' \+ view/);
    assert.match(push, /issue \? '\?issue=' \+ encodeURIComponent\(issue\) : ''/);
    assert.match(push, /TASK_VIEW_VALUES\.indexOf\(opts\.taskView\)/);
    assert.match(push, /VIEW_MODE_VALUES\.indexOf\(opts\.viewMode\)/);
    assert.match(push, /if \(!window\.history\.state && window\.history\.replaceState\)/, '冷启动仅在无 state 时回填');
    assert.match(push, /if \(issue\) state\.issue = issue/);
    assert.match(push, /if \(taskView\) state\.taskView = taskView/);
    assert.match(push, /if \(viewMode\) state\.viewMode = viewMode/);
    assert.doesNotMatch(push, /function _parseHashIssue/, '_parseHashIssue 应在 _pushHistory 外复用');
  });

  check('app.js popstate 回放保留 issue 上下文', function () {
    assert.match(APP_JS, /if \(s\.issue\) nav\(s\.view, s\.param, \{ seq: s\.seq, issue: s\.issue \}\);/);
    assert.match(APP_JS, /const hashIssue2 = _parseHashIssue\(hash\);/);
  });

  console.log('\n#8713 全部通过 (' + passed + '/' + passed + ')');
}

main().catch(function (e) {
  console.error(e && e.stack ? e.stack : e);
  process.exit(1);
});
