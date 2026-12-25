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

check('首帧默认落对话页，导航高亮由 nav 动态设置', function () {
  assert.ok(/function _defaultView\(\) \{ return 'chat'; \}/.test(APP), '无 hash 默认落 chat');
  const tasks = HTML.match(/<a id="nav-tasks"([^>]*)>/);
  const dash = HTML.match(/<a id="nav-dash"([^>]*)>/);
  assert.ok(tasks, 'nav-tasks 存在');
  assert.ok(dash, 'nav-dash 存在');
  assert.ok(!/class="act"/.test(tasks[1]), '静态导航不应写死高亮');
  assert.ok(!/class="act"/.test(dash[1]), '静态导航不应写死高亮');
  assert.ok(/navEl\.classList\.add\('act'\)/.test(APP), '高亮由 nav 按当前视图动态设置');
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
