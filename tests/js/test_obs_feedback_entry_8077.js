const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ObservabilityView.vue'),
  'utf8',
);

function extractFunction(src, name) {
  const i = src.indexOf('function ' + name + '(');
  assert.ok(i >= 0, 'missing function ' + name);
  let depth = 0;
  let started = false;
  let j = i;
  for (; j < src.length; j++) {
    const ch = src[j];
    if (ch === '{') {
      depth++;
      started = true;
    } else if (ch === '}') {
      depth--;
      if (started && depth === 0) {
        j++;
        break;
      }
    }
  }
  return src.slice(i, j);
}

const FB_MAX_LINE = VIEW.match(/const FB_MAX_LEN = \d+/);
assert.ok(FB_MAX_LINE, 'missing FB_MAX_LEN');
const CAN_SUBMIT = extractFunction(VIEW, 'canSubmitFeedback');
const PAGE_URL = extractFunction(VIEW, 'buildObsFeedbackPageUrl');
const PAYLOAD = extractFunction(VIEW, 'buildObsFeedbackPayload');
const TRACK = extractFunction(VIEW, 'trackFeedback');

const helpers = new Function(
  'G, t, console',
  [
    FB_MAX_LINE[0],
    TRACK,
    PAGE_URL,
    PAYLOAD,
    CAN_SUBMIT,
    'return { trackFeedback, buildObsFeedbackPageUrl, buildObsFeedbackPayload, canSubmitFeedback, FB_MAX_LEN };',
  ].join('\n'),
);

function loadHelpers(G, t, consoleObj) {
  return helpers(G || {}, t || function (k) { return k; }, consoleObj || console);
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('page_url 拼装上下文字段', function () {
  const h = loadHelpers();
  const url = h.buildObsFeedbackPageUrl({
    hash: '#observability/overview',
    section: 'inspect',
    tab: 'events',
    range: '24h',
    repo: 'org/demo',
    user: 'alice',
  });
  assert.ok(url.indexOf('#observability/overview?') === 0, url);
  assert.ok(/[?&]view=observability\b/.test(url), url);
  assert.ok(/[?&]section=inspect\b/.test(url), url);
  assert.ok(/[?&]tab=events\b/.test(url), url);
  assert.ok(/[?&]range=24h\b/.test(url), url);
  assert.ok(/[?&]repo=org%2Fdemo\b/.test(url), url);
  assert.ok(/[?&]user=alice\b/.test(url), url);
});

check('page_url 空上下文不拼对应字段', function () {
  const h = loadHelpers();
  const url = h.buildObsFeedbackPageUrl({ hash: '#observability/overview', section: 'overview', range: '24h' });
  assert.ok(!/[?&]repo=/.test(url), url);
  assert.ok(!/[?&]user=/.test(url), url);
  assert.ok(!/[?&]tab=/.test(url), url);
});

check('page_url 超长截断且不破坏 percent-encoding', function () {
  const h = loadHelpers();
  const url = h.buildObsFeedbackPageUrl({ hash: '#o/' + 'x'.repeat(493) + '%e4%b8%ad' });
  assert.ok(url.length <= 500, 'len=' + url.length);
  assert.ok(!/%[0-9a-fA-F]?$/.test(url), url.slice(-8));
});

check('提交参数契约 category/title/description/page_url/repo_key/feedback_kind', function () {
  const h = loadHelpers(null, function (k) { return k === 'fb.title' ? '驾驶舱反馈：找不到想看的内容' : k; });
  const p = h.buildObsFeedbackPayload('想看失败率对比', 'want_content', '#observability/overview?view=observability', 'org/demo');
  assert.strictEqual(p.category, 'suggestion');
  assert.strictEqual(p.title, '驾驶舱反馈：找不到想看的内容');
  assert.strictEqual(p.description, '想看失败率对比');
  assert.strictEqual(p.page_url, '#observability/overview?view=observability');
  assert.strictEqual(p.repo_key, 'org/demo');
  assert.strictEqual(p.feedback_kind, 'want_content');
});

check('面板校验：空内容/纯空白/超长/pending 均禁提交', function () {
  const h = loadHelpers();
  assert.strictEqual(h.canSubmitFeedback('', false), false);
  assert.strictEqual(h.canSubmitFeedback('   ', false), false);
  assert.strictEqual(h.canSubmitFeedback(null, false), false);
  assert.strictEqual(h.canSubmitFeedback('x'.repeat(501), false), false);
  assert.strictEqual(h.canSubmitFeedback('ok', true), false);
  assert.strictEqual(h.canSubmitFeedback('  ok  ', false), true);
  assert.strictEqual(h.canSubmitFeedback('x'.repeat(500), false), true);
});

check('打点：faro 可用时上报 obs_feedback 事件且不影响业务', function () {
  const events = [];
  const G = { __faro: { api: { pushEvent: function (n, attrs) { events.push({ n: n, attrs: attrs }); } } } };
  const h = loadHelpers(G);
  h.trackFeedback('click', { section: 'overview' });
  h.trackFeedback('submit_ok', { section: 'inspect', kind: 'other' });
  assert.strictEqual(events.length, 2);
  assert.strictEqual(events[0].n, 'obs_feedback');
  assert.strictEqual(events[0].attrs.action, 'click');
  assert.strictEqual(events[0].attrs.section, 'overview');
  assert.strictEqual(events[1].attrs.action, 'submit_ok');
  assert.strictEqual(events[1].attrs.kind, 'other');
  const hThrow = loadHelpers({ __faro: { api: { pushEvent: function () { throw new Error('boom'); } } } });
  assert.doesNotThrow(function () { hThrow.trackFeedback('expose', {}); });
});

check('打点：faro 不可用时 console 降级', function () {
  const infos = [];
  const consoleObj = { info: function () { infos.push(Array.prototype.slice.call(arguments)); }, error: function () {} };
  const h = loadHelpers({}, null, consoleObj);
  h.trackFeedback('expose', { section: 'overview' });
  assert.strictEqual(infos.length, 1);
  assert.strictEqual(infos[0][0], '[obs_feedback]');
});

check('入口登录态显隐与 768px 图标化', function () {
  assert.ok(/class="obv-headleft"/.test(VIEW));
  assert.ok(/v-if="fbLoggedIn"/.test(VIEW));
  assert.ok(/t\('fb\.entry'\)/.test(VIEW));
  assert.ok(/t\('fb\.entry_sub'\)/.test(VIEW));
  assert.ok(/@media \(max-width: 768px\)[\s\S]{0,200}\.obv-fb-full[\s\S]{0,80}display:\s*none/.test(VIEW));
  assert.ok(/fbLoggedIn\.value = isFbLoggedIn\(\)/.test(VIEW));
  assert.ok(/trackFbExposeOnce\(\)/.test(VIEW));
});

check('面板交互与提交绑定', function () {
  assert.ok(/v-if="fbOpen"/.test(VIEW));
  assert.ok(/v-for="k in fbKinds"/.test(VIEW));
  assert.ok(/fbKind\.value = 'missing_metric'/.test(VIEW));
  assert.ok(/:maxlength="FB_MAX_LEN"/.test(VIEW));
  assert.ok(/t\('fb\.count', \{ n: fbText\.length, max: FB_MAX_LEN \}\)/.test(VIEW));
  assert.ok(/:disabled="!canSubmitFeedback\(fbText, fbPending\)"/.test(VIEW));
  assert.ok(/fbPending \? t\('fb\.submitting'\) : t\('fb\.submit'\)/.test(VIEW));
  assert.ok(/trackFeedback\('expose'/.test(VIEW));
  assert.ok(/trackFeedback\('click'/.test(VIEW));
  assert.ok(/trackFeedback\('submit_ok'/.test(VIEW));
  assert.ok(/trackFeedback\('submit_fail'/.test(VIEW));
  assert.ok(/API\(\)\s*\.post\('\/feedback', buildObsFeedbackPayload\(/.test(VIEW));
  assert.ok(/G\.app\.showToast\(t\('fb\.login_required'\)\)/.test(VIEW));
  assert.ok(/G\.app\.showToast\(t\('fb\.success'\)\)/.test(VIEW));
});

check('i18n fb.* 键 zh/en 齐备', function () {
  const need = [
    'entry', 'entry_sub', 'title', 'placeholder', 'kind_missing_metric', 'kind_want_content',
    'kind_other', 'submit', 'submitting', 'cancel', 'success', 'failed', 'login_required', 'count',
  ];
  for (const lang of ['zh', 'en']) {
    const pack = JSON.parse(
      fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'observability.json'), 'utf8'),
    );
    const fb = pack.fb || {};
    for (const k of need) {
      assert.ok(typeof fb[k] === 'string' && fb[k].length > 0, lang + ' missing fb.' + k);
    }
  }
});

console.log('\n驾驶舱反馈入口全部通过 (' + passed + '/10)');