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
  const attr = /\son[a-z]+\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let m;
  while ((m = attr.exec(src))) {
    const value = m[1] !== undefined ? m[1] : (m[2] || '');
    const appRef = /\bapp\.([A-Za-z_$][\w$]*)/g;
    let r;
    while ((r = appRef.exec(value))) refs.add(r[1]);
  }
  return refs;
}

const EXPORTS = exportedNames(APP);

check('导出列表解析非空且含事故符号', function () {
  assert.ok(EXPORTS.size > 30, '导出列表解析到的名字过少（' + EXPORTS.size + '），正则失配');
  ['nav', 'showToast', 'toggleRepoPicker'].forEach(function (n) {
    assert.ok(EXPORTS.has(n), '导出列表应含 ' + n);
  });
});

check('#5404 事故符号三要素齐全（定义 / 导出 / 壳页按钮引用）', function () {
  assert.ok(/function toggleRepoPicker\s*\(/.test(APP), '应有 toggleRepoPicker 函数定义');
  assert.ok(EXPORTS.has('toggleRepoPicker'), 'toggleRepoPicker 必须在导出列表里');
  assert.ok(
    /id="repoPickerBtn"[^>]*onclick="app\.toggleRepoPicker\(event\)"/.test(INDEX),
    '仓库下拉触发器应绑定 app.toggleRepoPicker(event)',
  );
});

check('shell/index.html 全量内联 handler 均已导出', function () {
  const refs = inlineHandlerRefs(INDEX);
  assert.ok(refs.size >= 10, 'index.html 内联 app.* handler 数量异常（' + refs.size + '），正则失配');
  const missing = [...refs].filter(function (n) { return !EXPORTS.has(n); });
  assert.deepStrictEqual(
    missing,
    [],
    '以下内联 handler 调用了 app.X 但 X 未导出（点击即 TypeError）: ' + missing.join(', '),
  );
});

check('守卫自证：内存构造缺失符号场景必须判红', function () {
  const brokenApp = APP.replace(/toggleRepoPicker, /, '');
  assert.ok(!exportedNames(brokenApp).has('toggleRepoPicker'),
    '负例前置：裁掉导出项后应解析不到 toggleRepoPicker');
  const missing = [...inlineHandlerRefs(INDEX)].filter(function (n) {
    return !exportedNames(brokenApp).has(n);
  });
  assert.ok(missing.indexOf('toggleRepoPicker') >= 0,
    '负例应报出 toggleRepoPicker（实际缺失集合: ' + missing.join(', ') + '）');
});

check('守卫自证：单引号与无括号引用同样纳入对照', function () {
  const refs = inlineHandlerRefs(
    "<button onclick='app.foo()'></button><div onchange=\"app.bar\"></div>",
  );
  assert.ok(refs.has('foo'), '单引号 attribute 中的 app.foo 应被识别');
  assert.ok(refs.has('bar'), '无括号的 app.bar 引用应被识别');
});

console.log('\n[test_issue_5404_shell_inline_symbols] ' + passed + ' checks passed');