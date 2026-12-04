/*
 * Issue #6011：shell 内联 handler 里对 getElementById(...) 的 .style 解引用必须判空。
 *
 * 事故形态（2026-12-04 线上）：组织切换器的「管理」入口 / switchOrg 入口 / 创建组织
 * 入口在 onclick 内联脚本里直接写
 *   document.getElementById('tbOrgMenu').style.display = 'none'
 * 导航后节点被 #pageContent 的 Vue 挂载覆盖移除，getElementById 返回 null，
 * 于是 null.style 抛 Uncaught TypeError。同族写法共 5 处：
 *   1599（_orgCreateMenuItem 共享模板）、1726/1811（工作台/大厅「管理」入口）、
 *   1730/1815（两处 switchOrg 入口）。
 *
 * 本文件做机械盘点（对齐 test_beta_apply_inline_handlers.js 的思路）：
 *   1. app.js / index.html 内联 onclick handler 中不得存在未判空的
 *      `getElementById(...).style` 直接解引用；
 *   2. 两个菜单节点（tbOrgMenu / lobbyOrgMenu）都要有 `var m=...;if(m)...` 判空形态，
 *      禁止只修一侧；
 *   3. 静态资源 app.js 的版本参数已自增（线上旧产物 v=351 需刷新缓存）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const APP_PATH = path.join(ROOT, 'src/api/frontend/shell/js/app.js');
const INDEX_PATH = path.join(ROOT, 'src/api/frontend/shell/index.html');
const APP = fs.readFileSync(APP_PATH, 'utf8');
const INDEX = fs.readFileSync(INDEX_PATH, 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

// 未判空形态：getElementById('x').style  —— 中间不许有别的访问（.style 紧跟右括号）
const UNCHECKED = /getElementById\([^)]*\)\.style/g;

// 内联 handler 上下文：这些行承载 onclick/onchange 等内联事件脚本
function inlineHandlerLines(src) {
  return src.split('\n').filter(function (line) {
    return /\son[a-z]+\s*=/.test(line);
  });
}

function uncheckedInstances(src) {
  const hits = [];
  inlineHandlerLines(src).forEach(function (line) {
    const m = line.match(UNCHECKED);
    if (m) hits.push(m[0]);
  });
  return hits;
}

check('app.js 内联 handler 无未判空的 getElementById(...).style', function () {
  const hits = uncheckedInstances(APP);
  assert.deepStrictEqual(
    hits,
    [],
    '以下内联 handler 直接解引用 .style，节点不存在时抛 TypeError：' + hits.join(' | '),
  );
});

check('index.html 内联 handler 无未判空的 getElementById(...).style', function () {
  const hits = uncheckedInstances(INDEX);
  assert.deepStrictEqual(
    hits,
    [],
    'index.html 内联 handler 未判空：' + hits.join(' | '),
  );
});

check('两个菜单节点都按「先取节点再判空」修复（禁止只修一侧）', function () {
  ['tbOrgMenu', 'lobbyOrgMenu'].forEach(function (id) {
    const guarded = new RegExp(
      'var m=document\\.getElementById\\(\\\\\'' + id + '\\\\\'\\);if\\(m\\)m\\.style\\.display',
    );
    assert.ok(guarded.test(APP), '节点 ' + id + ' 应改为 var m=...;if(m)m.style.display=... 判空形态');
  });
  // 共享创建入口模板同样要判空（menuId 动态）
  const create = APP.slice(APP.indexOf('function _orgCreateMenuItem'));
  assert.ok(/var m=document\.getElementById\(/.test(create), '_orgCreateMenuItem 应先取节点');
  assert.ok(/if\(m\)m\.style\.display/.test(create), '_orgCreateMenuItem 应对节点判空');
});

check('app.js 静态资源版本已自增（>351）', function () {
  const m = INDEX.match(/\/static\/js\/app\.js\?v=(\d+)/);
  assert.ok(m, 'index.html 应引用 /static/js/app.js?v=N');
  assert.ok(Number(m[1]) > 351, 'app.js 版本参数应自增以破缓存，当前 v=' + m[1]);
});

console.log('\n[test_issue_6011_org_inline_handler_null_check] ' + passed + ' checks passed');