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

function exportedNames(src) {
  const at = src.indexOf('window.app = app');
  assert.ok(at > 0, 'app.js 里应存在 window.app = app 赋值（导出契约锚点）');
  const head = src.slice(0, at);
  const start = head.lastIndexOf('return {');
  assert.ok(start > 0, '应能在 window.app = app 之前找到 return {...} 导出列表');
  const end = head.indexOf('};', start);
  assert.ok(end > start, 'return {...} 导出列表应以 }; 结束');
  const body = head.slice(start + 'return {'.length, end);
  const names = new Set();
  const re = /(?:^|,)\s*([A-Za-z_$][\w$]*)\s*(?::\s*([A-Za-z_$][\w$]*))?/g;
  let m;
  while ((m = re.exec(body))) {
    names.add(m[1]);
    if (m[2]) names.add(m[2]);
  }
  return names;
}

function inlineHandlerRefs(src) {
  const refs = new Set();
  const re = /\son[a-z]+\s*=\s*"\s*app\.([A-Za-z_$][\w$]*)\s*\(/g;
  let m;
  while ((m = re.exec(src))) refs.add(m[1]);
  return refs;
}

const EXPORTS = exportedNames(APP);

check('导出列表解析非空且含已知方法', function () {
  assert.ok(EXPORTS.size > 30, '导出列表解析到的名字过少（' + EXPORTS.size + '），正则失配');
  ['nav', 'showToast', 'openBetaApply', 'submitBetaApply'].forEach(function (n) {
    assert.ok(EXPORTS.has(n), '导出列表应含 ' + n);
  });
});

check('app.js 内联 handler 全部已导出', function () {
  const refs = inlineHandlerRefs(APP);
  assert.ok(refs.size > 0, 'app.js 里应存在内联 app.* handler');
  const missing = [...refs].filter(function (n) { return !EXPORTS.has(n); });
  assert.deepStrictEqual(
    missing,
    [],
    '以下 inline handler 调用了 app.X 但 X 没有导出（点了会 TypeError）: ' + missing.join(', '),
  );
});

check('shell/index.html 内联 handler 全部已导出', function () {
  const refs = inlineHandlerRefs(INDEX);
  assert.ok(refs.size > 0, 'index.html 里应存在内联 app.* handler');
  const missing = [...refs].filter(function (n) { return !EXPORTS.has(n); });
  assert.deepStrictEqual(
    missing,
    [],
    'index.html 里 app.X 未导出: ' + missing.join(', '),
  );
});

check('内测申请发码链路三要素齐全', function () {
  assert.ok(/function sendBetaApplyCode\s*\(/.test(APP), '应有 sendBetaApplyCode 函数定义');
  assert.ok(
    /id="betaSendCodeBtn"[^>]*onclick="app\.sendBetaApplyCode\(\)"/.test(APP),
    '发码按钮应绑定 app.sendBetaApplyCode()',
  );
  assert.ok(EXPORTS.has('sendBetaApplyCode'), 'sendBetaApplyCode 必须在导出列表里');
});

check('发码点击后进入「发送中…」且失败/校验错误落在字段旁', function () {
  const fn = APP.slice(APP.indexOf('function sendBetaApplyCode'));
  const body = fn.slice(0, fn.indexOf('\n  function '));
  assert.ok(/beta_form_sending/.test(body), '发码请求期间按钮应显示「发送中…」键');
  assert.ok(/_baShowCodeMsg\(/.test(body), '错误应同时写到 betaCodeMsg 字段提示');
  assert.ok(/id="betaCodeMsg"/.test(APP), '模板里应有 betaCodeMsg 提示挂载点');
});

console.log('\n[test_beta_apply_inline_handlers] ' + passed + ' checks passed');