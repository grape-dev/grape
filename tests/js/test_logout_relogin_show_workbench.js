const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'), 'utf8');

function funcBody(name) {
  const start = APP.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'app.js 缺少 ' + name);
  const rest = APP.slice(start + 1);
  const next = rest.search(/\n  function [A-Za-z_]/);
  return next >= 0 ? rest.slice(0, next) : rest;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('登录页仍会把工作台收起（内联 none 的前提）', function () {
  const body = funcBody('showLogin');
  assert.ok(/\$\('sidebar'\)\.style\.display = 'none'/.test(body), 'showLogin 应收起 sidebar');
  assert.ok(/\$\('mainView'\)\.style\.display = 'none'/.test(body), 'showLogin 应收起 mainView');
});

check('showApp 清掉内联 display，交回 CSS 显示工作台', function () {
  const body = funcBody('showApp');
  assert.ok(/\$\('sidebar'\)\.style\.display = ''/.test(body),
    'showApp 必须清空 sidebar 的内联 display，否则重新登录后侧栏状态依赖 loadRepos');
  assert.ok(/\$\('mainView'\)\.style\.display = ''/.test(body),
    'showApp 必须清空 mainView 的内联 display，否则深链 #dash 直登时主区空白');
  assert.ok(/loadProfile\(\)/.test(body), 'showApp 仍应继续走 loadProfile → _bootRestore 路由');
});

console.log('\n退出→重登工作台可见性回归 全部通过 (' + passed + '/2)');