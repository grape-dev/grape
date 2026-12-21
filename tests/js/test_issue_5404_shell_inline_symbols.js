/*
 * Issue #5404：壳页内联 handler 引用的 app.* 必须存在于 app.js 导出表。
 *
 * 事故形态（2026-12-03 线上 P0）：发布产物错配——shell/index.html 写死
 *   <button onclick="app.toggleRepoPicker(event)">
 * 但同批发布的 /static/js/app.js 是未重建的旧 bundle，无该函数，点击报
 * `TypeError: app.toggleRepoPicker is not a function`（8 用户 / 9 session / 18 次，
 * 覆盖 #dash、#event、场景市场、autopilot 详情、#tasks 等全部 app 路径）。
 * 源码两文件均含符号（#5269 成对引入），错的是产物——所以本守卫同时给
 * scripts/check_shell_inline_handlers.py（产物级）当解析口径的源级参照。
 *
 * 与 tests/js/test_beta_apply_inline_handlers.js（#4481）同族但断言面更宽：
 *   #4481 钉 beta-apply 链路三要素 + 全量导出对照；
 *   本守卫专钉 #5404 事故符号 toggleRepoPicker 的「定义/导出/按钮引用」三要素
 *   全部在场，并对 index.html 全量 onclick 符号做机械对照（缺失集合必须为空），
 *   另含内置负例（内存构造缺失符号场景）自证判红能力——不依赖手工破坏源文件。
 *
 * 运行：node tests/js/test_issue_5404_shell_inline_symbols.js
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

// —— 解析器：app.js 末尾 window.app = app 之前最后一个 return {...} 即对外导出表 ——
// （与 #4481 守卫同口径：导出表是 onclick="app.X" 真正调用的面）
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

// 内联 handler 引用：onclick="app.foo(...)" / onchange="app.bar(event)"
function inlineHandlerRefs(src) {
  const refs = new Set();
  const re = /\son[a-z]+\s*=\s*"\s*app\.([A-Za-z_$][\w$]*)\s*\(/g;
  let m;
  while ((m = re.exec(src))) refs.add(m[1]);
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
  // 模拟 #5404 事故形态：html 引用 app.toggleRepoPicker，app.js 导出表被裁掉该项。
  // 只在内存里跑解析器（不写文件），证明「符号缺失 → 非空缺失集合」判红路径可用。
  const brokenApp = APP.replace(/toggleRepoPicker, /, '');
  assert.ok(!exportedNames(brokenApp).has('toggleRepoPicker'),
    '负例前置：裁掉导出项后应解析不到 toggleRepoPicker');
  const missing = [...inlineHandlerRefs(INDEX)].filter(function (n) {
    return !exportedNames(brokenApp).has(n);
  });
  assert.ok(missing.indexOf('toggleRepoPicker') >= 0,
    '负例应报出 toggleRepoPicker（实际缺失集合: ' + missing.join(', ') + '）');
});

console.log('\n[test_issue_5404_shell_inline_symbols] ' + passed + ' checks passed');
