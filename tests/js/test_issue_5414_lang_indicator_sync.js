/*
 * Issue #5414 — 外观页/管理后台切换语言后，顶栏「中 / EN」选中态同步。
 *
 * 根因：G.I18N.setLang() 已派发 grape:langchange，但 shell/index.html 未订阅；
 * 顶栏刷新只挂在 DOMContentLoaded 与 _setAppLang 内，设置页/管理后台直调
 * G.I18N.setLang() 绕过了 _setAppLang，指示器滞后一拍。
 *
 * 修法约束（Spec）：顶层作用域注册一次监听；回调只调 _updateAppLangLabel()，
 * 严禁使用 event.detail.lang（首个派发早于 loadPacks，语言包全失败时状态不提交，
 * detail.lang 会点亮未生效语言）；_updateAppLangLabel 内部以 I18N.getLang() 为唯一来源。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '../..');
const HTML = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/index.html'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

// 从给定左花括号起做配对扫描，返回匹配的 { start, end }（含两端括号）
function braceRange(src, openIndex) {
  assert.strictEqual(src[openIndex], '{', '花括号定位失败');
  let depth = 0;
  for (let i = openIndex; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return { start: openIndex, end: i };
    }
  }
  throw new Error('花括号不闭合');
}

// 按函数名锚定，不按行号（行号会随提交漂移）
function functionBody(src, name) {
  const head = 'function ' + name + '(';
  const start = src.indexOf(head);
  assert.ok(start >= 0, 'index.html 应定义 ' + name);
  const brace = src.indexOf('{', start + head.length);
  assert.ok(brace > start, name + ' 函数体定位失败');
  const range = braceRange(src, brace);
  return src.slice(range.start + 1, range.end);
}

// 定位 DOMContentLoaded 回调块的 [start, end]（用于验证监听在其之外注册）
function domContentLoadedRange(src) {
  const marker = "document.addEventListener('DOMContentLoaded'";
  const start = src.indexOf(marker);
  assert.ok(start >= 0, '应存在 DOMContentLoaded 监听');
  const brace = src.indexOf('{', start);
  return { start: start, end: braceRange(src, brace).end };
}

// 提取 grape:langchange 监听注册（回调体单独返回，供“无 detail.lang”断言）
function langchangeListener(src) {
  const re = /window\.addEventListener\(\s*['"]grape:langchange['"]\s*,\s*function\s*\(\s*\)\s*\{([\s\S]*?)\}\s*\)/g;
  const matches = [];
  let m;
  while ((m = re.exec(src)) !== null) {
    matches.push({ index: m.index, body: m[1] });
  }
  return matches;
}

check('shell 顶层注册了一次 grape:langchange 监听', function () {
  const listeners = langchangeListener(HTML);
  assert.strictEqual(listeners.length, 1, 'index.html 应且仅应注册一次 grape:langchange 监听');
});

check('监听注册在 DOMContentLoaded 之外（避免随导航重复注册）', function () {
  const listeners = langchangeListener(HTML);
  const range = domContentLoadedRange(HTML);
  assert.ok(
    listeners[0].index < range.start || listeners[0].index > range.end,
    'grape:langchange 监听必须在 DOMContentLoaded 之外注册',
  );
});

check('回调只调用 _updateAppLangLabel()，不使用 event.detail.lang', function () {
  const body = langchangeListener(HTML)[0].body;
  assert.ok(/_updateAppLangLabel\s*\(\s*\)/.test(body), '回调应调用 _updateAppLangLabel()');
  assert.ok(!/detail\s*\.\s*lang/.test(body), '回调禁止使用 event.detail.lang（首派发早于状态提交）');
  assert.ok(!/\bevent\b/.test(body), '回调不得依赖 event 参数');
});

check('_setAppLang 内既有 _updateAppLangLabel() 调用保留（幂等）', function () {
  const body = functionBody(HTML, '_setAppLang');
  assert.ok(/_updateAppLangLabel\s*\(\s*\)/.test(body), '_setAppLang 内应保留 _updateAppLangLabel() 调用');
});

check('_updateAppLangLabel 以 I18N.getLang() 为唯一取色来源', function () {
  const body = functionBody(HTML, '_updateAppLangLabel');
  assert.ok(/I18N\.getLang\s*\(\s*\)/.test(body), '_updateAppLangLabel 必须调用 I18N.getLang()');
  assert.ok(!/detail\s*\.\s*lang/.test(body), '_updateAppLangLabel 不得读取 detail.lang');
});

check('行为：detail.lang 与 getLang 不一致时仍以 getLang 为准', function () {
  const listener = langchangeListener(HTML)[0];
  const updateBody = functionBody(HTML, '_updateAppLangLabel');
  // 用真实的 _updateAppLangLabel + 监听回调运行：getLang()=zh，detail.lang=en
  const snippet =
    'function _updateAppLangLabel(){' + updateBody + '}\n' +
    "window.addEventListener('grape:langchange', function(){" + listener.body + '});';
  const zhBtn = {
    textContent: '中',
    active: null,
    pressed: null,
    getAttribute: function (name) { return name === 'data-lang' ? 'zh' : null; },
    setAttribute: function (name, value) { if (name === 'aria-pressed') zhBtn.pressed = value; },
    style: {},
    classList: { toggle: function (_, active) { zhBtn.active = active; } },
  };
  const enBtn = {
    textContent: 'EN',
    active: null,
    pressed: null,
    getAttribute: function (name) { return name === 'data-lang' ? 'en' : null; },
    setAttribute: function (name, value) { if (name === 'aria-pressed') enBtn.pressed = value; },
    style: {},
    classList: { toggle: function (_, active) { enBtn.active = active; } },
  };
  const label = { textContent: '' };
  const sandbox = {
    window: {
      addEventListener: function (type, fn) {
        assert.strictEqual(type, 'grape:langchange');
        sandbox.__handler = fn;
      },
    },
    document: {
      getElementById: function (id) {
        if (id === 'tbLangToggle') {
          return { querySelectorAll: function () { return [zhBtn, enBtn]; } };
        }
        if (id === 'langSwitchLabel') return label;
        return null;
      },
    },
    I18N: { getLang: function () { return 'zh'; } },
  };
  vm.runInNewContext(snippet, sandbox);
  assert.strictEqual(typeof sandbox.__handler, 'function', '应注册事件回调');

  sandbox.__handler({ detail: { lang: 'en' } });
  assert.strictEqual(zhBtn.active, true, 'getLang()=zh 时中文按钮应为 active');
  assert.strictEqual(enBtn.active, false, 'detail.lang=en 不得覆盖 getLang()=zh');
  assert.strictEqual(label.textContent, 'EN', '中文态应保持与 getLang() 一致的单按钮文案');
});

console.log('\n#5414 全部通过 (' + passed + '/6)');