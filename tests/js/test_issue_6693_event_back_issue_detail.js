/*
 * Issue #6693 — 事件详情页「返回需求详情」打开事件所属 Issue 详情。
 *
 * 行为级（import 纯逻辑模块实测）：
 *   1. 事件所属需求号解析：`#12`/`12` 取号，`#pr_<n>_<scene>`（PR 订阅伪 id）与
 *      `#0`（非需求哨兵）一律视为无 Issue；nav_issue_id 回退同样排除伪 id。
 *   2. 返回落点判定：有真实 Issue 号且带 repo_key → 直达该仓详情；否则任务在列表 →
 *      任务详情；都没有 → 回列表（调用方须提示，不静默）。
 * 接线级：EventView / IssuesView 引用该模块而非各自复制解析。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const ROOT = path.resolve(__dirname, '../..');
const APP_SRC = path.join(ROOT, 'src/api/frontend/app/src');
const NAV = path.join(APP_SRC, 'lib/event-issue-nav.js');
const EVENT_VIEW = path.join(APP_SRC, 'views/EventView.vue');
const ISSUES_VIEW = path.join(APP_SRC, 'views/IssuesView.vue');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

async function main() {
  const nav = await import(pathToFileURL(NAV).href);

  check('parseIssueNumber 取真实 Issue 号', function () {
    assert.strictEqual(nav.parseIssueNumber('#6693'), '6693');
    assert.strictEqual(nav.parseIssueNumber('6693'), '6693');
    assert.strictEqual(nav.parseIssueNumber(' #12 '), '12');
  });

  check('parseIssueNumber 排除 PR 订阅伪 id', function () {
    assert.strictEqual(nav.parseIssueNumber('#pr_3666_abc'), '', '带场景后缀的伪 id');
    assert.strictEqual(nav.parseIssueNumber('#pr_3666'), '', '无场景后缀的伪 id');
    assert.strictEqual(nav.parseIssueNumber('pr_3666_scene'), '');
  });

  check('parseIssueNumber 排除 #0 非需求哨兵与空值', function () {
    assert.strictEqual(nav.parseIssueNumber('#0'), '');
    assert.strictEqual(nav.parseIssueNumber('0'), '');
    assert.strictEqual(nav.parseIssueNumber(''), '');
    assert.strictEqual(nav.parseIssueNumber(null), '');
    assert.strictEqual(nav.parseIssueNumber(undefined), '');
    assert.strictEqual(nav.parseIssueNumber('#no-digits'), '');
  });

  check('eventIssueNumber: PR 事件的 nav_issue_id 回退不得解析出 PR 号', function () {
    // 后端对 #pr_* 置 nav_scope='issue' 且 nav_issue_id=issue_id —— 必须同口径排除，
    // 否则 PR 事件会 nav('tasks', 3666) 打开错误的 Issue 详情。
    assert.strictEqual(
      nav.eventIssueNumber({
        issue_id: '#pr_3666_abc',
        nav_scope: 'issue',
        nav_issue_id: '#pr_3666_abc',
      }),
      ''
    );
  });

  check('eventIssueNumber: #0 事件保持无关联', function () {
    assert.strictEqual(
      nav.eventIssueNumber({ issue_id: '#0', nav_scope: 'issue', nav_issue_id: '#0' }),
      ''
    );
  });

  check('eventIssueNumber: 真实 Issue 直接取号 / 仅 nav 回退取号', function () {
    assert.strictEqual(
      nav.eventIssueNumber({ issue_id: '#6693', nav_scope: 'issue', nav_issue_id: '#6693' }),
      '6693'
    );
    assert.strictEqual(
      nav.eventIssueNumber({ issue_id: '', nav_scope: 'issue', nav_issue_id: '#7' }),
      '7'
    );
    assert.strictEqual(
      nav.eventIssueNumber({ issue_id: '#0', nav_scope: 'agent', nav_issue_id: '' }),
      ''
    );
  });

  check('resolveBackTarget: 有号且有仓库 → 直达详情', function () {
    assert.deepStrictEqual(nav.resolveBackTarget('6693', 'gitcode:acme/demo', false), {
      action: 'issue',
      num: '6693',
    });
    assert.deepStrictEqual(nav.resolveBackTarget('#6693', 'acme/demo', true), {
      action: 'issue',
      num: '6693',
    });
  });

  check('resolveBackTarget: 有号但无仓库 → 不跨仓误开，回列表', function () {
    assert.deepStrictEqual(nav.resolveBackTarget('6693', '', false), { action: 'list' });
    assert.deepStrictEqual(nav.resolveBackTarget('6693', '   ', false), { action: 'list' });
  });

  check('resolveBackTarget: 无号但任务在列表 → 任务详情；都不在 → 回列表', function () {
    assert.deepStrictEqual(nav.resolveBackTarget('', '', true), { action: 'task' });
    assert.deepStrictEqual(nav.resolveBackTarget('', 'acme/demo', true), { action: 'task' });
    assert.deepStrictEqual(nav.resolveBackTarget('', '', false), { action: 'list' });
  });

  const ev = fs.readFileSync(EVENT_VIEW, 'utf8');
  check('EventView 引用共享解析模块（无重复实现）', function () {
    assert.ok(/from '\.\.\/lib\/event-issue-nav\.js'/.test(ev), '应 import 共享模块');
    assert.ok(/eventIssueNumber\(data\.value\)/.test(ev), '事件号应走共享函数');
    assert.ok(/parseIssueNumber\(data\.value\.issue_id\)/.test(ev), '流水线号应复用同函数');
    assert.ok(!/raw\.startsWith\('#pr_'\)/.test(ev), '不应再内联重复 PR 前缀判断');
  });

  const iv = fs.readFileSync(ISSUES_VIEW, 'utf8');
  check('IssuesView 桥接按落点判定并给出可见提示', function () {
    assert.ok(/from '\.\.\/lib\/event-issue-nav\.js'/.test(iv), '应 import 共享模块');
    assert.ok(/resolveBackTarget\(issueNum, repoKey/.test(iv), '落点应走共享函数');
    assert.ok(/showToast\(t\('back_target_unavailable'\)\)/.test(iv), '回列表前应有可见提示');
  });

  console.log('\n#6693 全部通过 (' + passed + '/' + passed + ')');
}

main().catch(function (e) {
  console.error(e && e.stack ? e.stack : e);
  process.exit(1);
});