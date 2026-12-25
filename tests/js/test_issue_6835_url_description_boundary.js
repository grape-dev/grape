/*
 * Issue #6835 — 评论/PR 链接把中文括号说明拼入 URL 导致 404（渲染侧回归）
 *
 * 运行：node tests/js/test_issue_6835_url_description_boundary.js
 *
 * 做法：用 vendored marked 加载真实 src/api/frontend/shell/js/api.js，跑真实
 * renderMarkdown，断言渲染后的 href 只含纯 URL、说明仍作为正文。
 *
 * 断言项：
 *   T1 「URL（head=…，base=…，N 文件 +M 行）」→ href 仅纯 URL，说明在 <a> 之外
 *   T2 URL 后直接跟中文/全角标点（破折号、省略号、间隔号、全角括号）均断开
 *   T3 显式 markdown 链接 [文字](URL) 不被改写
 *   T4 英文半角括号原样保留（是链接自身的合法字符，不能当边界）
 *   T5 边界函数幂等；SSE 产出的 _html 与 renderMarkdown 共用同一实现
 *   T6 Issues/Chat/事件 渲染入口都经 window.renderMarkdown 收口
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');

function loadMarked() {
  const src = fs.readFileSync(path.join(SHELL, 'js/vendor/marked.min.js'), 'utf8');
  const mod = { exports: {} };
  new Function('module', 'exports', 'window', src)(mod, mod.exports, {});
  return mod.exports;
}

function loadRender() {
  const API_JS = fs.readFileSync(path.join(SHELL, 'js/api.js'), 'utf8');
  assert.ok(API_JS.indexOf('window.renderMarkdown = renderMarkdown') >= 0,
    'api.js 应导出 window.renderMarkdown');
  assert.ok(API_JS.indexOf('window.separateBareUrlDescription = separateBareUrlDescription') >= 0,
    'api.js 应导出 window.separateBareUrlDescription');
  const marked = loadMarked();
  const windowObj = {
    marked: marked,
    addEventListener: function () {},
    removeEventListener: function () {},
    dispatchEvent: function () {},
  };
  const runner = new Function(
    '__env',
    'var window = __env.window, document = __env.document, I18N = __env.I18N,'
      + ' app = __env.app, marked = __env.marked, localStorage = __env.localStorage,'
      + ' sessionStorage = __env.sessionStorage, location = __env.location,'
      + ' fetch = __env.fetch, performance = __env.performance, navigator = __env.navigator;\n'
      + API_JS
      + '\n;return { renderMarkdown: window.renderMarkdown,'
      + ' separateBareUrlDescription: window.separateBareUrlDescription };'
  );
  const env = {
    window: windowObj,
    document: {
      createElement: function () {
        return { style: {}, appendChild: function () {}, setAttribute: function () {} };
      },
      getElementById: function () {
        return null;
      },
      body: { appendChild: function () {} },
      documentElement: { appendChild: function () {} },
    },
    I18N: { getLang: function () { return 'zh'; }, t: function (k, v, f) { return f || k; } },
    app: { nav: function () {} },
    marked: marked,
    localStorage: { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} },
    sessionStorage: { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} },
    location: { pathname: '/app/', search: '', href: 'https://grape.test/app/' },
    fetch: function () {
      return Promise.resolve({ ok: true, json: function () { return Promise.resolve({}); } });
    },
    performance: { now: function () { return 0; } },
    navigator: { sendBeacon: function () {} },
  };
  return runner(env);
}

const impl = loadRender();
assert.strictEqual(typeof impl.renderMarkdown, 'function', 'window.renderMarkdown 应可调用');
assert.strictEqual(typeof impl.separateBareUrlDescription, 'function',
  'window.separateBareUrlDescription 应导出供非 markdown 入口复用');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function hrefs(html) {
  const out = [];
  const re = /href="([^"]*)"/g;
  let m;
  while ((m = re.exec(html))) out.push(m[1]);
  return out;
}

const SAMPLE = 'https://gitcode.com/L-Seven/gloss/merge_requests/1'
  + '（head=feat/issue-1，base=main，5 文件 +2407 行）';
const SAMPLE_URL = 'https://gitcode.com/L-Seven/gloss/merge_requests/1';

check('T1 中文括号说明链接渲染后 href 仅纯 URL、说明留在正文', function () {
  const html = impl.renderMarkdown(SAMPLE);
  assert.deepStrictEqual(hrefs(html), [SAMPLE_URL]);
  assert.ok(html.indexOf('%EF%BC%88') < 0, '全角括号不得进入 href（percent-encode）');
  const afterAnchor = html.split('</a>')[1] || '';
  assert.ok(afterAnchor.indexOf('（head=feat/issue-1，base=main，5 文件 +2407 行）') >= 0,
    '说明文字应保留为链接之外的正文');
});

check('T1b 说明里的文件数/行数不被吞进链接', function () {
  const html = impl.renderMarkdown('PR ' + SAMPLE);
  assert.deepStrictEqual(hrefs(html), [SAMPLE_URL]);
  assert.ok(html.indexOf('5 文件 +2407 行') >= 0, '文件数与行数应作为正文可见');
});

check('T2 中文标点（破折号/省略号/间隔号/全角括号）均断开边界', function () {
  const cases = [
    ['https://gitcode.com/o/r/pull/5—说明', 'https://gitcode.com/o/r/pull/5', '—说明'],
    ['https://gitcode.com/o/r/pull/6…说明', 'https://gitcode.com/o/r/pull/6', '…说明'],
    ['https://gitcode.com/o/r/pull/7·说明', 'https://gitcode.com/o/r/pull/7', '·说明'],
    ['https://gitcode.com/o/r/pull/8）后续', 'https://gitcode.com/o/r/pull/8', '）后续'],
  ];
  for (const [input, href, tail] of cases) {
    const html = impl.renderMarkdown(input);
    assert.deepStrictEqual(hrefs(html), [href], input);
    assert.ok((html.split('</a>')[1] || '').indexOf(tail) >= 0, input);
  }
});

check('T3 显式 markdown 链接不被改写', function () {
  const html = impl.renderMarkdown('[#1](https://gitcode.com/o/r/pull/1) （head=a）');
  assert.deepStrictEqual(hrefs(html), ['https://gitcode.com/o/r/pull/1']);
  assert.ok(html.indexOf('>#1</a>') >= 0, '链接文字应保留');
  assert.ok(html.indexOf('（head=a）') >= 0, '链接外说明应保留');
  assert.strictEqual(
    impl.separateBareUrlDescription('[#1](https://gitcode.com/o/r/pull/1) （head=a）'),
    '[#1](https://gitcode.com/o/r/pull/1) （head=a）');
});

check('T4 英文半角括号链接原样保留', function () {
  const raw = 'https://gitcode.com/o/r/pull/3(foo)';
  assert.strictEqual(impl.separateBareUrlDescription(raw), raw);
  assert.deepStrictEqual(hrefs(impl.renderMarkdown(raw)), [raw]);
});

check('T5 边界函数幂等', function () {
  const once = impl.separateBareUrlDescription(SAMPLE);
  assert.strictEqual(impl.separateBareUrlDescription(once), once);
});

check('T6 Issues/Chat/事件 渲染入口均经 renderMarkdown 收口', function () {
  const chat = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/ChatView.vue'), 'utf8');
  const event = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/EventView.vue'), 'utf8');
  assert.ok(/renderMarkdown\(m\.content \|\| ''\)/.test(chat), 'Chat 气泡正文应经 renderMarkdown');
  assert.ok(/upsertBubble\(renderMarkdown\(finalText\)\)/.test(chat), 'SSE 气泡 _html 应经 renderMarkdown');
  assert.ok(/renderMarkdown\(result\)/.test(event), '事件结论应经 renderMarkdown');
  assert.ok(/renderMarkdown\(m\.content \|\| ''\)/.test(event), '事件会话气泡应经 renderMarkdown');
  const api = impl.renderMarkdown('x');
  assert.strictEqual(typeof api, 'string');
});

console.log('\n#6835 全部通过 (' + passed + '/' + passed + ')');