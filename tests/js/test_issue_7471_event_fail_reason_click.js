/*
 * Issue #7471 — 运行失败事件「展开全文/一键反馈」点击无效与失败详情空态。
 *
 * 失败原因框由 v-html 渲染，其动作元素依赖容器上的事件委托。本用例把
 * failReasonText/onInfoClick 源码取出后真实执行：点击「展开全文」必须切换
 * failExpanded 并改变渲染结果，而不是只断言模板里出现过字符串。
 *
 * 同时覆盖 AC2：失败详情「无内容」与「加载失败」是两种不同文案。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/EventView.vue'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/events.json'), 'utf8')
);
const EN = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/events.json'), 'utf8')
);

const failSrc = VIEW.slice(
  VIEW.indexOf('const failExpanded = ref(false)'),
  VIEW.indexOf('// 换事件时收起失败原因')
);
const clickSrc = VIEW.slice(
  VIEW.indexOf('function onInfoClick(ev) {'),
  VIEW.indexOf('// ── 折叠区块 ──')
);
assert.ok(failSrc.includes('const failReasonText = computed'), '未能截取 failReasonText');
assert.ok(clickSrc.includes('failtoggle'), '未能截取 onInfoClick');

function makeHarness(eventData, opts) {
  const options = opts || {};
  const ref = (v) => ({ value: v });
  const computed = (fn) => ({
    get value() {
      return fn();
    },
  });
  const watch = () => {};
  const data = { value: eventData };
  const t = (k) => k;
  const esc = (s) =>
    String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  const noop = () => {};
  const factory = new Function(
    'ref',
    'computed',
    'watch',
    'data',
    't',
    'esc',
    'redispatch',
    'openClearSelfLoop',
    'localRetry',
    'openA2aRedo',
    'doTerminateEvent',
    'openTaskLog',
    'openInlineLog',
    'openFeedback',
    failSrc +
      '\n' +
      clickSrc +
      '\n; return { failReasonText: failReasonText, failExpanded: failExpanded, onInfoClick: onInfoClick };'
  );
  const h = factory(
    ref,
    computed,
    watch,
    data,
    t,
    esc,
    {},
    noop,
    {},
    noop,
    noop,
    noop,
    noop,
    options.openFeedback || noop
  );
  h.click = (act) =>
    h.onInfoClick({ target: { closest: () => ({ dataset: { evAct: act } }) } });
  return h;
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('失败原因框容器绑定事件委托', function () {
  const tag = (VIEW.match(/<div[^>]*id="evFailReason"[^>]*>/) || [])[0] || '';
  assert.ok(
    tag.includes('@click="onInfoClick($event)"'),
    'evFailReason 容器应绑定 onInfoClick，否则 v-html 内的动作元素点击无效'
  );
  assert.ok(tag.includes('v-html="failReasonText"'), '失败原因框应渲染 failReasonText');
});

check('长原因点击「展开全文」真实切换渲染结果', function () {
  const long = '失败原因'.repeat(60);
  const h = makeHarness({ status: 'failed', failure_info: { message: long } });
  const collapsed = h.failReasonText.value;
  assert.ok(collapsed.includes('data-ev-act="failtoggle"'), '超过 200 字应出现展开入口');
  assert.ok(collapsed.includes('fail_expand'), '收起态应展示「展开全文」');
  assert.ok(!collapsed.includes('>' + long + '<'), '收起态不应渲染全文');
  assert.ok(collapsed.includes('…'), '收起态应截断并带省略号');

  h.click('failtoggle');
  const expanded = h.failReasonText.value;
  assert.ok(expanded.includes(long), '点击展开后应渲染完整原因');
  assert.ok(expanded.includes('fail_collapse'), '展开态应展示「收起」');
  assert.ok(!expanded.includes('…'), '展开态不应再截断');

  h.click('failtoggle');
  assert.ok(!h.failReasonText.value.includes(long), '再次点击应收回全文');
});

check('短原因不出现展开入口', function () {
  const h = makeHarness({ status: 'failed', failure_info: { message: '短暂失败' } });
  const html = h.failReasonText.value;
  assert.ok(!html.includes('data-ev-act="failtoggle"'), '不足 200 字不应出现展开入口');
  assert.ok(html.includes('短暂失败'), '短原因应直接渲染');
});

check('点击「一键反馈」触发反馈回调', function () {
  let opened = 0;
  const h = makeHarness(
    { status: 'failed', failure_info: { message: 'boom' } },
    { openFeedback: () => (opened += 1) }
  );
  h.click('failfeedback');
  assert.strictEqual(opened, 1, '点击一键反馈应打开反馈弹窗');
});

check('无失败详情时展示显式空态而非静默', function () {
  const html = makeHarness({ status: 'failed' }).failReasonText.value;
  assert.ok(html.includes('no_fail_reason'), '应展示「暂无失败原因」空态');
  assert.ok(!html.includes('fail_detail_load_failed'), '无内容不应误报加载失败');
});

check('结构化详情无法解析时展示加载失败', function () {
  const html = makeHarness({ status: 'failed', failure_info: '{not-json' }).failReasonText.value;
  assert.ok(html.includes('fail_detail_load_failed'), '解析失败应展示加载失败提示');
  assert.ok(!html.includes('no_fail_reason'), '加载失败不应与「无内容」混用');
});

check('历史事件缺结构化字段时保留降级提示', function () {
  const html = makeHarness({ status: 'failed', result: '旧事件的失败文本' }).failReasonText.value;
  assert.ok(html.includes('fail_legacy_hint'), '有结果文本但缺结构化字段应走降级提示');
  assert.ok(html.includes('旧事件的失败文本'), '降级提示不应吞掉已有失败文本');
});

check('结构化失败详情按字段渲染', function () {
  const html = makeHarness({
    status: 'failed',
    failure_info: {
      message: 'boom',
      phase_label: 'coding',
      error_type: 'TimeoutError',
      runtime: 'rt',
      agent: 'ag',
    },
  }).failReasonText.value;
  assert.ok(html.includes('fail_phase') && html.includes('coding'), '应渲染失败阶段');
  assert.ok(html.includes('fail_type') && html.includes('TimeoutError'), '应渲染异常类型');
  assert.ok(html.includes('fail_engine') && html.includes('rt / ag'), '应渲染执行引擎');
});

check('zh/en 空态与展开文案齐备', function () {
  ['no_fail_reason', 'fail_detail_load_failed', 'fail_expand', 'fail_collapse'].forEach(function (k) {
    assert.ok(ZH[k], 'zh 缺 ' + k);
    assert.ok(EN[k], 'en 缺 ' + k);
  });
});

console.log('\n#7471 全部通过 (' + passed + '/' + passed + ')');
