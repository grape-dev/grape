/*
 * Issue #7586 — 未安装原因必须走 i18n 文案映射，不得把后端自由诊断文本拼进界面
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/RuntimesView.vue'), 'utf8');

function fnBody(name) {
  const i = VIEW.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('未找到 ' + name);
  let d = 0, started = false;
  for (let j = i; j < VIEW.length; j++) {
    if (VIEW[j] === '{') { d++; started = true; }
    else if (VIEW[j] === '}') { d--; if (started && d === 0) return VIEW.slice(i, j + 1); }
  }
  throw new Error(name + ' 括号不闭合');
}

const reasonBody = fnBody('installReasonText');
const stateBody = fnBody('installStateText');

function locale(lang) {
  return JSON.parse(fs.readFileSync(
    path.join(ROOT, 'src/api/frontend/shell/locales', lang, 'runtimes.json'), 'utf8'));
}

function tFor(dict) {
  return function (key) {
    const v = key.split('.').reduce((o, p) => (o && typeof o === 'object' ? o[p] : undefined), dict);
    return typeof v === 'string' ? v : key;
  };
}

for (const lang of ['zh', 'en']) {
  const d = locale(lang);
  const render = new Function('rt', 't', reasonBody + '\n' + stateBody + '\nreturn installStateText(rt);');
  const t = tFor(d);

  const missing = render({
    install_state: 'missing',
    reason: 'backend CLI not found / engine not installed',
    reason_code: 'cli_missing',
  }, t);
  assert.strictEqual(missing, d.label.not_installed + ' · ' + d.label.install_reason.cli_missing,
    lang + ' 应渲染语言包文案');
  assert.ok(!missing.includes('backend CLI not found'), lang + ' 不得原样拼接后端诊断文本');

  // 旧后端无 reason_code：仍只输出语言包兜底文案，不泄露后端原文
  const fallback = render({
    install_state: 'missing',
    reason: 'raw backend diagnostic',
    reason_code: '',
  }, t);
  assert.strictEqual(fallback, d.label.not_installed + ' · ' + d.label.install_reason.unavailable,
    lang + ' 未知原因应回落语言包兜底文案');
  assert.ok(!fallback.includes('raw backend diagnostic'), lang + ' 兜底仍不得拼接原始 reason');

  const codes = ['cli_missing', 'permission_denied', 'probe_timeout', 'probe_failed', 'unavailable'];
  for (const code of codes) {
    assert.ok(d.label.install_reason && typeof d.label.install_reason[code] === 'string' &&
      d.label.install_reason[code].trim().length > 0, lang + ' 缺 label.install_reason.' + code);
  }
}

console.log('  ✓ installStateText zh/en i18n mapping');
