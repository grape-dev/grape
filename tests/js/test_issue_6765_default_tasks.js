/*
 * Issue #6765 — 无 hash 进入工作台默认落「需求中心」（tasks）的非行为面断言：
 *   首帧导航高亮落在 nav-tasks，以及 tasks/深链视图仍留在路由表。
 * 默认落点与深链直达的行为由 tests/js/test_app_deeplink.js 覆盖。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'), 'utf8');
const HTML = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/index.html'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('首帧导航高亮在 nav-tasks 而非 nav-dash', function () {
  const tasks = HTML.match(/<a id="nav-tasks"([^>]*)>/);
  const dash = HTML.match(/<a id="nav-dash"([^>]*)>/);
  assert.ok(tasks, 'nav-tasks 存在');
  assert.ok(dash, 'nav-dash 存在');
  assert.ok(/class="act"/.test(tasks[1]), 'nav-tasks 应带 act');
  assert.ok(!/class="act"/.test(dash[1]), 'nav-dash 不应带 act');
});

check('tasks 与深链视图仍在路由表，tasks 不依赖仓库', function () {
  assert.ok(/['"]tasks['"]/.test(APP), 'tasks 仍在 VIEWS');
  const noRepo = APP.match(/NO_REPO_VIEWS\s*=\s*\[([^\]]*)\]/);
  assert.ok(noRepo && /'tasks'/.test(noRepo[1]), 'tasks ∈ NO_REPO_VIEWS（无仓库可落）');
  ['event', 'issue', 'dash'].forEach(function (v) {
    assert.ok(new RegExp("['\"]" + v + "['\"]").test(APP), '深链视图 ' + v + ' 仍在路由表');
  });
});

console.log('\n#6765 全部通过 (' + passed + '/2)');
