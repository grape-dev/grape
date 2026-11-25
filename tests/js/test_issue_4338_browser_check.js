/*
 * Issue #4338：入口能力检测（browser-check.js）行为回归。
 *
 * 现场：Chrome 57 解析 /static/js/api.js 的 `?.` 失败 → fmtLocalTime 未定义 → 30s
 * boot-watchdog 只给「重试」，整页不可用。修复要求入口先自检，低于基线时给升级提示页
 * 并中止后续解析（不产生 SyntaxError、不进入重试循环）。
 *
 * 本用例用 vm 沙箱真实执行 browser-check.js 两次：
 *   1. 支持基线 → 什么都不做（不能误伤主流浏览器，遮住整页）；
 *   2. 不支持   → 揭示 #browserUpgrade、打 data-browser-unsupported、window.stop()。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const CODE = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/js/browser-check.js'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function runSandbox(opts) {
  const state = { stop: 0, attrs: {}, hiddenRemoved: false, className: null };
  const el = {
    removeAttribute: function () { state.hiddenRemoved = true; },
    set className(v) { state.className = v; },
  };
  const win = { stop: function () { state.stop++; } };
  if (opts.promise !== false) win.Promise = function Promise() {};
  if (opts.urlSearchParams !== false) win.URLSearchParams = function URLSearchParams() {};

  const sandbox = {
    window: win,
    document: {
      documentElement: { setAttribute: function (k, v) { state.attrs[k] = v; } },
      getElementById: function () { return el; },
    },
  };
  if (opts.noNewSyntax) {
    // 模拟 Chrome<80：`new Function('var o={}; o.a?.b')` 在编译期抛 SyntaxError
    sandbox.Function = function () { throw new SyntaxError('Unexpected token .'); };
  }
  vm.runInNewContext(CODE, sandbox);
  return { state: state, win: win };
}

check('支持基线的浏览器：不揭示提示页、不中止解析', function () {
  const r = runSandbox({});
  assert.strictEqual(r.state.stop, 0, '主流浏览器不得调用 window.stop()');
  assert.deepStrictEqual(r.state.attrs, {}, '主流浏览器不得打 data-browser-unsupported');
  assert.strictEqual(r.state.hiddenRemoved, false);
  assert.strictEqual(r.win.__GRAPE_BROWSER_UNSUPPORTED__, undefined);
});

check('不支持 ES2019 的引擎：揭示升级页并 window.stop()', function () {
  const r = runSandbox({ noNewSyntax: true });
  assert.strictEqual(r.win.__GRAPE_BROWSER_UNSUPPORTED__, true);
  assert.strictEqual(r.state.attrs['data-browser-unsupported'], '1');
  assert.strictEqual(r.state.hiddenRemoved, true, '必须去掉 #browserUpgrade 的 hidden');
  assert.strictEqual(r.state.className, 'bu-on');
  assert.strictEqual(r.state.stop, 1, '必须中止后续解析，避免刷 SyntaxError');
});

check('缺少 URLSearchParams 的基础 API 探测同样降级', function () {
  const r = runSandbox({ urlSearchParams: false });
  assert.strictEqual(r.state.stop, 1);
  assert.strictEqual(r.win.__GRAPE_BROWSER_UNSUPPORTED__, true);
});

check('检测脚本本身只能是 ES5（否则旧引擎连检测都跑不起来）', function () {
  // 探测语句本身就在字符串里（`new Function('...?.b...')`），先剥离注释与字符串再断言
  const code = CODE
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/\/\/[^\n]*/g, '')
    .replace(/'(?:[^'\\]|\\.)*'/g, "''")
    .replace(/"(?:[^"\\]|\\.)*"/g, '""');
  ['=>', '`', '?.', '??', '||=', '&&='].forEach(function (tok) {
    assert.ok(code.indexOf(tok) < 0, 'browser-check.js 不得出现 ' + tok);
  });
  assert.ok(!/\b(let|const|class)\s/.test(code), 'browser-check.js 不得使用 let/const/class');
});

check('补齐 Array/String.prototype.at（ES2022 运行期 API，转译不降级）', function () {
  const state = { stop: 0 };
  const win = { stop: function () { state.stop++; }, Promise: function Promise() {}, URLSearchParams: function URLSearchParams() {} };
  const sandbox = {
    window: win,
    document: {
      documentElement: { setAttribute: function () {} },
      getElementById: function () { return null; },
    },
  };
  const ctx = vm.createContext(sandbox);
  vm.runInContext('delete Array.prototype.at; delete String.prototype.at;', ctx);
  vm.runInContext(CODE, ctx);
  assert.strictEqual(vm.runInContext('typeof Array.prototype.at', ctx), 'function');
  assert.strictEqual(vm.runInContext('[10,20,30].at(-1)', ctx), 30);
  assert.strictEqual(vm.runInContext('"abc".at(0)', ctx), 'a');
  assert.strictEqual(state.stop, 0, '补齐运行期 API 不得误触升级页');
});

console.log('\n入口能力检测全部通过 (' + passed + '/5)');