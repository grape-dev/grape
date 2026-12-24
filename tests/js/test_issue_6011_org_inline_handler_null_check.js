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

const UNCHECKED = /getElementById\([^)]*\)\.style/g;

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