/*
 * Issue #7908 — 失败事件「一键反馈」点击链路与反馈提交提示回归。
 *
 * 覆盖：
 *  - 失败原因框容器事件委托把 failfeedback 交给 openFeedback；
 *  - openFeedback 在全局入口已注册时直接携带 event_seq 打开对话框；
 *  - 全局入口尚未注册时加载反馈入口模块后再打开，加载失败时给出可见提示（不静默）；
 *  - FeedbackDialog 提交携带 contextSeq(event_seq) 与 repo_key，成功/失败均有 toast。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/EventView.vue'),
  'utf8'
);
const DIALOG = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/FeedbackDialog.vue'),
  'utf8'
);
const HOST = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/feedback-dialog-host.js'),
  'utf8'
);
const ENTRY = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/entries/feedback-dialog.js'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/events.json'), 'utf8')
);
const EN = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/events.json'), 'utf8')
);

const openSrc = VIEW.slice(
  VIEW.indexOf('function openFeedback() {'),
  VIEW.indexOf('// ── 重派发')
);
const failedToastSrc = VIEW.slice(
  VIEW.indexOf('function showFeedbackOpenFailed() {'),
  VIEW.indexOf('function openFeedback() {')
);
const clickSrc = VIEW.slice(
  VIEW.indexOf('function onInfoClick(ev) {'),
  VIEW.indexOf('// ── 折叠区块 ──')
);
const dialogSrc = DIALOG.slice(
  DIALOG.indexOf('const open = ref(false)'),
  DIALOG.indexOf('defineExpose({ show, close })')
).trim();

assert.ok(openSrc.includes('event_seq'), '未能截取 openFeedback');
assert.ok(failedToastSrc.includes('feedback_open_failed'), '未能截取 showFeedbackOpenFailed');
assert.ok(
  !failedToastSrc.includes('DEFAULTS'),
  'showFeedbackOpenFailed 不得重复 t() 的回退逻辑'
);
assert.ok(clickSrc.includes("act === 'failfeedback') openFeedback()"), '未能截取 onInfoClick');
assert.ok(
  dialogSrc.includes('contextSeq.value = opts.event_seq'),
  '未能截取 FeedbackDialog.show 的 event_seq 注入'
);
assert.ok(
  VIEW.includes("import('./feedback-dialog-host.js')"),
  'EventView 应加载共享反馈宿主模块，避免入口延迟注册时点击静默失效'
);
assert.ok(
  !VIEW.includes("import('./entries/feedback-dialog.js')"),
  'EventView 不得动态 import 无版本入口 URL，避免与壳页入口重复求值'
);
assert.ok(
  ENTRY.includes("import '../feedback-dialog-host.js'"),
  '反馈入口应复用共享反馈宿主模块'
);
assert.ok(
  HOST.includes('window.openFeedbackDialog = openFeedbackDialog'),
  '共享反馈宿主模块应注册全局打开契约'
);

function makeRef(v) {
  return { value: v };
}

function makeOpenFeedback(overrides) {
  const o = overrides || {};
  const toasts = [];
  const G = o.G || {
    window: {},
    app: { showToast: (m) => toasts.push(String(m)) },
  };
  const t =
    o.t ||
    function (k) {
      return ZH[k] || 'events.' + k;
    };
  const data = { value: { seq: 4242 } };
  const failedToast = new Function(
    'G',
    't',
    failedToastSrc + '\n; return showFeedbackOpenFailed;'
  )(G, t);
  const fn = new Function(
    'G',
    'data',
    't',
    'loadFeedbackDialogEntry',
    'showFeedbackOpenFailed',
    openSrc + '\n; return openFeedback;'
  )(
    G,
    data,
    t,
    o.loadFeedbackDialogEntry || (() => Promise.resolve()),
    o.showFeedbackOpenFailed || failedToast
  );
  return { fn, G, toasts };
}

function makeDialogHarness(options) {
  const opt = options || {};
  const toasts = [];
  const posted = [];
  const G = {
    API: {
      get: () => Promise.resolve(null),
      post: (p, body) => {
        posted.push({ p, body });
        return opt.postError ? Promise.reject(opt.postError) : Promise.resolve({ id: 1 });
      },
    },
    app: {
      showToast: (m) => toasts.push(String(m)),
      currentRepo: () => ({ owner: 'o', name: 'r' }),
    },
    I18N: { t: (k) => k, getLang: () => 'zh' },
  };
  const factory = new Function(
    'ref',
    'G',
    'window',
    dialogSrc +
      '\n; return { show, close, submit, open, contextSeq, formTitle, formDesc, submitting };'
  );
  const h = factory(makeRef, G, { location: { hash: '#event/4242' } });
  return { h, G, toasts, posted };
}

function makeClick(openFeedback) {
  const factory = new Function(
    'data',
    'redispatch',
    'openClearSelfLoop',
    'localRetry',
    'openA2aRedo',
    'doTerminateEvent',
    'openTaskLog',
    'openInlineLog',
    'failExpanded',
    'openFeedback',
    'navEvent',
    clickSrc + '\n; return onInfoClick;'
  );
  return factory(
    { value: { seq: 4242 } },
    {},
    () => {},
    {},
    () => {},
    () => {},
    () => {},
    () => {},
    { value: false },
    openFeedback,
    () => {}
  );
}

function clickFailFeedback(handler) {
  handler({ target: { closest: () => ({ dataset: { evAct: 'failfeedback' } }) } });
}

function tick() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

async function run() {
  let passed = 0;
  async function check(name, fn) {
    await fn();
    passed++;
    console.log('  ✓ ' + name);
  }

  await check('失败原因框绑定事件委托且按钮走 failfeedback', async function () {
    const tag = (VIEW.match(/<div[^>]*id="evFailReason"[^>]*>/) || [])[0] || '';
    assert.ok(tag.includes('@click="onInfoClick($event)"'), 'evFailReason 缺事件委托');
    assert.ok(tag.includes('v-html="failReasonText"'), 'evFailReason 缺 v-html');
    assert.ok(VIEW.includes('data-ev-act="failfeedback"'), '缺一键反馈按钮');
  });

  await check('全局入口已注册时直接携带 event_seq 打开', async function () {
    let got = null;
    const h = makeOpenFeedback();
    h.G.window.openFeedbackDialog = (opts) => (got = opts);
    h.fn();
    assert.deepStrictEqual(got, { event_seq: 4242 });
  });

  await check('全局入口未注册时按需加载共享宿主模块后再打开', async function () {
    let got = null;
    let loaded = 0;
    const dialog = makeDialogHarness();
    const G = { window: {}, app: { showToast: () => {} } };
    const h = makeOpenFeedback({
      G,
      loadFeedbackDialogEntry: () => {
        loaded += 1;
        G.window.openFeedbackDialog = (opts) => {
          got = opts;
          dialog.h.show(opts);
        };
        return Promise.resolve();
      },
    });
    h.fn();
    await tick();
    assert.strictEqual(loaded, 1, '应触发反馈宿主模块加载');
    assert.deepStrictEqual(got, { event_seq: 4242 });
    assert.strictEqual(dialog.h.contextSeq.value, 4242, 'show 应注入 event_seq');
  });

  await check('反馈入口加载失败时给出可见提示而非静默', async function () {
    const zhMsg = ZH.feedback_open_failed;
    assert.ok(zhMsg, 'zh events.json 缺 feedback_open_failed');
    assert.ok(EN.feedback_open_failed, 'en events.json 缺 feedback_open_failed');
    const toasts = [];
    const h = makeOpenFeedback({
      G: {
        window: {},
        app: { showToast: (m) => toasts.push(String(m)) },
      },
      loadFeedbackDialogEntry: () => Promise.reject(new Error('load failed')),
    });
    h.fn();
    await tick();
    assert.ok(
      toasts.includes(zhMsg),
      '加载失败应提示事件反馈弹窗不可用: ' + JSON.stringify(toasts)
    );
  });

  await check('点击一键反馈经事件委托打开、注入 event_seq 并提交成功', async function () {
    const dialog = makeDialogHarness();
    dialog.G.window = { openFeedbackDialog: (opts) => dialog.h.show(opts) };
    const openH = makeOpenFeedback({
      G: dialog.G,
      t: (k) => ZH[k] || 'events.' + k,
    });
    const click = makeClick(openH.fn);
    clickFailFeedback(click);
    assert.strictEqual(dialog.h.open.value, true, '点击 failfeedback 应打开反馈对话框');
    assert.strictEqual(dialog.h.contextSeq.value, 4242, 'show 应注入点击事件的 seq');
    dialog.h.formTitle.value = ' title ';
    dialog.h.formDesc.value = ' desc ';
    dialog.h.submit();
    await tick();
    assert.strictEqual(dialog.h.open.value, false, '提交成功应关闭对话框');
    assert.deepStrictEqual(dialog.toasts, ['反馈已提交，感谢您的反馈！']);
    assert.strictEqual(dialog.posted.length, 1);
    assert.strictEqual(dialog.posted[0].p, '/feedback');
    assert.strictEqual(dialog.posted[0].body.event_seq, 4242);
    assert.strictEqual(dialog.posted[0].body.repo_key, 'o/r');
    assert.strictEqual(dialog.posted[0].body.title, 'title');
  });

  await check('提交失败展示可理解错误提示且不关闭', async function () {
    const dialog = makeDialogHarness({ postError: new Error('server exploded') });
    dialog.h.show({ event_seq: 7 });
    assert.strictEqual(dialog.h.contextSeq.value, 7);
    dialog.h.formTitle.value = 'title';
    dialog.h.formDesc.value = 'desc';
    dialog.h.submit();
    await tick();
    assert.deepStrictEqual(dialog.toasts, ['server exploded']);
    assert.strictEqual(dialog.h.open.value, true, '提交失败不应关闭对话框');
    assert.strictEqual(dialog.h.submitting.value, false, '失败后应恢复提交按钮状态');
  });

  console.log('\n#7908 全部通过 (' + passed + '/' + passed + ')');
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});