/*
 * boot-watchdog 登录态判据回归（PR #2629 / 架构守护 F1、F2）。
 *
 * 看门狗在 index.html 内联脚本里，30s 后判断「页面是不是还停在 #pageContent.loading」。
 * 三条判据必须同时成立才允许跳过：
 *   1. 匿名访客停在登录页：__grapeLoginShown=true 且登录卡已挂载 → 不报（本修复的目标）；
 *   2. 登录卡模块加载失败（宿主管空）：仍要报 —— 否则白屏无提示、无 RUM；
 *   3. 入口脚本 app.js 没执行到 showApp：仍要报 —— 这正是看门狗存在的意义。
 *
 * 直接执行 index.html 里那段看门狗 IIFE，DOM/定时器用最小桩替代。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HTML = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/shell/index.html'), 'utf8',
);

// 抠出看门狗 IIFE：从 var BOOT_WATCHDOG_MS 所在函数起到 `}, BOOT_WATCHDOG_MS);\n})();`
const marker = 'var BOOT_WATCHDOG_MS';
const startAt = HTML.indexOf(marker);
assert.ok(startAt > 0, 'index.html 里找不到 BOOT_WATCHDOG_MS 看门狗');
const openAt = HTML.lastIndexOf('(function () {', startAt);
const endAt = HTML.indexOf('}, BOOT_WATCHDOG_MS);', startAt);
assert.ok(openAt > 0 && endAt > startAt, '看门狗 IIFE 边界定位失败');
const CODE = HTML.slice(openAt, endAt + '}, BOOT_WATCHDOG_MS);'.length) + '\n})();';

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function runWatchdog(state) {
  const fired = { fired: false, html: '' };
  const pageContent = {
    innerHTML: '<div class="loading">加载中...</div>',
    querySelector: function (sel) {
      return this.innerHTML.indexOf(sel.replace('.', '')) >= 0 ? {} : null;
    },
  };
  const loginView = {
    innerHTML: '<div id="loginVueHost"></div>',
    classList: {
      contains: function (c) { return c === 'hid' ? !!state.loginViewHid : false; },
    },
  };
  const loginHost = state.loginCardRendered === null
    ? null
    : { children: state.loginCardRendered ? [{}] : [] };
  const elements = { pageContent: pageContent, loginView: loginView };
  if (loginHost) elements.loginVueHost = loginHost;

  let timer = null;
  const win = {};
  if (state.loginShown) win.__grapeLoginShown = true;
  if (state.browserUnsupported) win.__GRAPE_BROWSER_UNSUPPORTED__ = true;
  if (state.currentView) win._currentView = 'dash';
  win.location = { pathname: state.path || '/app/', reload: function () {} };

  const sandbox = {
    window: win,
    location: win.location,
    document: {
      getElementById: function (id) {
        if (id === 'pageContent') {
          if (state.noPageContent) return null;
          return pageContent;
        }
        if (id === 'loginVueHost') return loginHost;
        if (id === 'loginView') return loginView;
        return null;
      },
    },
    setTimeout: function (fn) { timer = fn; },
    console: { warn: function () { fired.warnLogged = true; } },
    localStorage: { clear: function () {} },
    sessionStorage: { clear: function () {} },
  };
  sandbox.window.document = sandbox.document;
  vm.runInNewContext(CODE, sandbox);
  assert.ok(typeof timer === 'function', '看门狗必须注册 30s 定时器');

  // 触发 30s 回调，记录是否写入了重试入口
  const beforePc = pageContent.innerHTML;
  const beforeLv = loginView.innerHTML;
  timer();
  fired.intoPageContent = pageContent.innerHTML !== beforePc;
  fired.intoLoginView = loginView.innerHTML !== beforeLv;
  fired.fired = fired.intoPageContent || fired.intoLoginView;
  fired.html = pageContent.innerHTML + loginView.innerHTML;
  fired.warnLogged = !!fired.warnLogged;
  return fired;
}

check('匿名访客停在登录页（卡片已渲染）→ 不误报', function () {
  const r = runWatchdog({ loginShown: true, loginCardRendered: true });
  assert.strictEqual(r.fired, false, '登录页正常渲染时不得弹「加载超时」');
  assert.strictEqual(r.warnLogged, false, '不得打 [boot-watchdog] 日志');
});

check('登录卡模块加载失败（宿主管空）→ 必须报，且落在登录容器里', function () {
  const r = runWatchdog({ loginShown: true, loginCardRendered: false });
  assert.strictEqual(r.fired, true, '登录卡没渲染出来时必须给重试入口');
  assert.strictEqual(r.intoLoginView, true, '登录路径下重试入口必须写进可见的 #loginView');
  assert.strictEqual(r.intoPageContent, false, '#pageContent 此时被 mainView 隐藏，不能写那里');
  assert.strictEqual(r.warnLogged, true, '必须留下 [boot-watchdog] 日志给 RUM');
});

check('标志为真但宿主节点缺失（模板改名等）→ 必须报', function () {
  const r = runWatchdog({ loginShown: true, loginCardRendered: null });
  assert.strictEqual(r.fired, true, '宿主不存在不能被当成「登录卡已渲染」');
});

check('入口脚本未执行（无标志、loginView 无 hid）→ 必须报', function () {
  const r = runWatchdog({ loginShown: false, loginCardRendered: false, loginViewHid: false });
  assert.strictEqual(r.fired, true, 'app.js 没跑起来时看门狗不得被 DOM 默认态放过');
});

check('登录后真卡顿（标志已复位、页面仍 loading）→ 必须报', function () {
  const r = runWatchdog({ loginShown: false, loginCardRendered: true });
  assert.strictEqual(r.fired, true, '登录后的首屏卡顿仍要被抓到');
});

check('非 /app/ 路径 → 不看门狗', function () {
  const r = runWatchdog({ loginShown: false, loginCardRendered: false, path: '/static/login.html' });
  assert.strictEqual(r.fired, false);
});

check('低于基线的浏览器（升级提示页）→ 不叠加重试入口', function () {
  const r = runWatchdog({ loginShown: false, loginCardRendered: false, browserUnsupported: true });
  assert.strictEqual(r.fired, false);
});

console.log('\n' + passed + ' passed');
