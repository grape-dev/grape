/*
 * Issue #6830 — 删除会话/清空/删除项目确认弹窗不可见、不可见态仍可静默删除
 *
 * 缺陷：`.chat-del-pop` 默认态恒 `opacity:0`，只有 `.show` 恢复可见；
 *   Vue 迁移后三处复用点（ChatView 删除会话、EventView 清空会话 / 删除项目）
 *   均未挂 `.show`，点 ✕ 只见蒙板，且不可见的「确认」按钮仍可点。
 *
 * 前端无组件单测框架，沿用仓库 tests/js 源码+沙箱口径：
 *   T1 CSS：默认态隐藏且不可交互（visibility:hidden / pointer-events:none），
 *           `.show` 恢复可见可交互；入场动画 keyframes 齐备，居中弹窗有独立动画。
 *   T2 三处复用点：弹窗绑定 `.show`，打开后经 nextTick+requestAnimationFrame 挂 `.show`。
 *   T3 静默删除防护：三处确认处理在入场完成（ready）前直接返回。
 *   T4 行为：抽 askDeleteConv 入沙箱，验证「隐藏帧 → 挂 show」时序。
 *
 * 运行：node tests/js/test_issue_6830_del_pop_visibility.js
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const FE = path.join(ROOT, 'src/api/frontend');
const CSS = fs.readFileSync(path.join(FE, 'app/src/styles/global/app.css'), 'utf8');
const CHAT = fs.readFileSync(path.join(FE, 'app/src/views/ChatView.vue'), 'utf8');
const EVENT = fs.readFileSync(path.join(FE, 'app/src/views/EventView.vue'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

function fnBody(src, name) {
  const i = src.indexOf('function ' + name + '(');
  assert.ok(i >= 0, '未找到函数 ' + name);
  let d = 0;
  let started = false;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') {
      d++;
      started = true;
    } else if (src[j] === '}') {
      d--;
      if (started && d === 0) return src.slice(i, j + 1);
    }
  }
  throw new Error(name + ' 括号不闭合');
}

function cssRule(selector) {
  const re = new RegExp(selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\{([^}]*)\\}');
  const m = re.exec(CSS);
  assert.ok(m, 'app.css 缺少规则 ' + selector);
  return m[1];
}

// ── T1 CSS 可见性契约 ──
check('T1a 默认态：隐藏且不可交互（opacity:0 + visibility:hidden + pointer-events:none）', function () {
  const body = cssRule('.chat-del-overlay .chat-del-pop');
  assert.ok(/opacity:\s*0\b/.test(body), '默认态应 opacity:0');
  assert.ok(/visibility:\s*hidden/.test(body), '默认态应 visibility:hidden（不可见且不可聚焦）');
  assert.ok(/pointer-events:\s*none/.test(body), '默认态应 pointer-events:none（不可点）');
});

check('T1b 入场态：挂 .show 后可见可交互', function () {
  const body = cssRule('.chat-del-overlay .chat-del-pop.show');
  assert.ok(/visibility:\s*visible/.test(body), '.show 应 visibility:visible');
  assert.ok(/pointer-events:\s*auto/.test(body), '.show 应 pointer-events:auto');
  assert.ok(/opacity:\s*1\b/.test(body), '.show 应 opacity:1');
});

check('T1c 入场动画齐备，居中弹窗（ev__centerpop）保留 translate 居中', function () {
  assert.ok(/@keyframes\s+chatDelPopIn\b/.test(CSS), '缺少默认入场 keyframes chatDelPopIn');
  assert.ok(/@keyframes\s+chatDelCenterPopIn\b/.test(CSS), '缺少居中入场 keyframes chatDelCenterPopIn');
  const center = cssRule('.chat-del-overlay .chat-del-pop.ev__centerpop');
  assert.ok(/translate\(-50%,\s*-50%\)/.test(center), 'ev__centerpop 默认态需保留 translate(-50%,-50%) 居中');
  const centerShow = cssRule('.chat-del-overlay .chat-del-pop.ev__centerpop.show');
  assert.ok(/animation-name:\s*chatDelCenterPopIn/.test(centerShow), '居中弹窗入场须用含 translate 的动画，避免覆盖居中 transform');
});

// ── T2 三处复用点挂 .show ──
check('T2a ChatView 删除会话弹窗绑定 show 并在打开后挂载', function () {
  assert.ok(/class="chat-del-pop cv__delpop"[^>]*:class="\{ show: delPopover\.show \}"/.test(CHAT),
    'ChatView 弹窗应绑定 delPopover.show');
  const body = fnBody(CHAT, 'askDeleteConv');
  assert.ok(/delPopover\.show = false/.test(body), 'askDeleteConv 应先复位 show');
  assert.ok(/nextTick\(/.test(body) && /requestAnimationFrame\(/.test(body) && /delPopover\.show = true/.test(body),
    'askDeleteConv 应经 nextTick+requestAnimationFrame 挂 show');
});

check('T2b EventView 清空会话 / 删除项目弹窗绑定 show 并在打开后挂载', function () {
  assert.ok(/class="chat-del-pop"[^>]*:class="\{ show: clearConv\.show \}"/.test(EVENT),
    '清空会话弹窗应绑定 clearConv.show');
  assert.ok(/class="chat-del-pop ev__centerpop"[^>]*:class="\{ show: projectDel\.show \}"/.test(EVENT),
    '删除项目弹窗应绑定 projectDel.show');
  ['askClearConv', 'quickDeleteKnowledge'].forEach(function (name) {
    const body = fnBody(EVENT, name);
    assert.ok(/show = false/.test(body), name + ' 应先复位 show');
    assert.ok(/nextTick\(/.test(body) && /requestAnimationFrame\(/.test(body) && /show = true/.test(body),
      name + ' 应经 nextTick+requestAnimationFrame 挂 show');
  });
});

// ── T3 静默删除防护 ──
check('T3 三处确认处理在入场完成前返回（ready 门禁）', function () {
  [['ChatView', CHAT, 'doDeleteConv'], ['EventView', EVENT, 'doClearConv'], ['EventView', EVENT, 'confirmProjectDelete']].forEach(
    function (row) {
      const body = fnBody(row[1], row[2]);
      assert.ok(/if\s*\(!\w+\.ready\)\s*return/.test(body), row[0] + ' ' + row[2] + ' 需在 ready 前直接返回，杜绝不可见态删除');
    }
  );
  // 关闭路径需复位 ready，避免复用残留
  ['closeDelPopover', 'closeClearConv', 'closeProjectDel'].forEach(function (name) {
    const src = name === 'closeDelPopover' ? CHAT : EVENT;
    const body = fnBody(src, name);
    assert.ok(/\.ready = false/.test(body), name + ' 应复位 ready');
    assert.ok(/\.show = false/.test(body), name + ' 应复位 show');
  });
});

// ── T4 行为：隐藏帧 → 挂 show ──
check('T4 askDeleteConv：nextTick 帧仍隐藏，随后挂 show 并进入 ready', function () {
  const sandbox = {
    delPopover: { open: false, show: true, ready: true, convId: '', pos: {} },
    G: { window: { innerWidth: 1280, innerHeight: 720, requestAnimationFrame: function (fn) { fn(); } } },
  };
  let showAtNextTick = null;
  const nextTick = function (fn) {
    showAtNextTick = sandbox.delPopover.show;
    fn();
  };
  const clearTimeout = function () {};
  const setTimeout = function (fn) {
    fn();
    return 1;
  };
  const POPOVER_READY_DELAY_MS = 200;
  const src =
    'var delPopover = arguments[0], nextTick = arguments[1], G = arguments[2],' +
    ' clearTimeout = arguments[3], setTimeout = arguments[4], POPOVER_READY_DELAY_MS = arguments[5];' +
    'var delPopoverReadyTimer = 0;' +
    fnBody(CHAT, 'askDeleteConv') +
    'askDeleteConv({ id: "c1" }, { clientX: 100, clientY: 100 });' +
    'return delPopover;';
  const result = new Function(src)(sandbox.delPopover, nextTick, sandbox.G, clearTimeout, setTimeout, POPOVER_READY_DELAY_MS);
  assert.strictEqual(showAtNextTick, false, '首帧渲染时应处于隐藏态（未挂 show）');
  assert.strictEqual(result.show, true, '打开后应挂 show 使弹窗可见');
  assert.strictEqual(result.open, true, '弹窗应处于打开态');
  assert.strictEqual(result.ready, true, '入场完成后应进入 ready');
});

// ── T5 行为：删除项目确认携带正确 scope ──
check('T5 quickDeleteKnowledge 打开时绑定 scope，确认删除以该 scope 调用', function () {
  const sandbox = { projectDel: { open: false, show: false, ready: false, scope: '' } };
  let deletedScope = null;
  const nextTick = function (fn) { fn(); };
  const clearTimeout = function () {};
  const setTimeout = function (fn) { fn(); return 1; };
  const deleteKnowledge = function (scope) { deletedScope = scope; };
  const POPOVER_READY_DELAY_MS = 200;
  const src =
    'var projectDel = arguments[0], nextTick = arguments[1], G = arguments[2],' +
    ' clearTimeout = arguments[3], setTimeout = arguments[4], deleteKnowledge = arguments[5], POPOVER_READY_DELAY_MS = arguments[6];' +
    'var projectDelReadyTimer = 0;' +
    fnBody(EVENT, 'quickDeleteKnowledge') +
    fnBody(EVENT, 'closeProjectDel') +
    fnBody(EVENT, 'confirmProjectDelete') +
    'quickDeleteKnowledge("project");' +
    'confirmProjectDelete();';
  const G = { window: { requestAnimationFrame: function (fn) { fn(); } } };
  new Function(src)(sandbox.projectDel, nextTick, G, clearTimeout, setTimeout, deleteKnowledge, POPOVER_READY_DELAY_MS);
  assert.strictEqual(deletedScope, 'project', '确认删除须以打开的 scope 调用 deleteKnowledge，而非空串');
});

console.log('\n#6830 删除确认弹窗可见性通过 (' + passed + '/' + passed + ')');