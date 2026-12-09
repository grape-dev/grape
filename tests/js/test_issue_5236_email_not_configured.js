/*
 * Issue #5236 账号页邮箱未配置降级恢复 — 静态断言测试
 *
 * 运行：node tests/js/test_issue_5236_email_not_configured.js
 *
 * 覆盖（源码检查方式，前端 Vue 视图无法在 pytest 中执行，与
 * test_issue_3469_change_email.js 同模式）：
 *   - 统一提示函数 showEmailNotConfiguredToast 按入口文案键 + 配置帮助深链
 *     调用 G.app.showToast(msg, t('email_not_configured_hint'), 6000, {text, url})，
 *     desc 非空（showToast 仅在 desc 非空时渲染链接），深链指向
 *     /static/help.html#/developer/04-storage-and-email；
 *   - 三入口分别连接 reset_pwd_blocked_by_email / set_pwd_blocked_by_email /
 *     change_email_blocked_by_email；
 *   - showResetPassword 的「无 email / 不可投递」set_password_needs_email 分支保持原样；
 *   - 邮箱卡未配置时渲染降级说明卡（email_service_not_configured_card + 同一深链），
 *     不再整块隐藏；
 *   - 5 个专用键在 zh/en 两份 locale 中齐备（0 死键）。
 */

const assert = require('assert');
const path = require('path');
const fs = require('fs');

const ROOT = path.resolve(__dirname, '..', '..');

function read(rel) {
  return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

let passed = 0, failed = 0;
function test(name, fn) {
  try { fn(); passed++; console.log('  ✓ ' + name); }
  catch (e) { failed++; console.log('  ✗ ' + name + '\n    ' + e.message); }
}

function slice(src, startMark, endMark) {
  const i = src.indexOf(startMark);
  assert.ok(i >= 0, '找不到起始锚点: ' + startMark);
  const j = src.indexOf(endMark, i + startMark.length);
  assert.ok(j > i, '找不到结束锚点: ' + endMark);
  return src.slice(i, j);
}

const HELP_URL = '/static/help.html#/developer/04-storage-and-email';
const BLOCKED_KEYS = [
  'reset_pwd_blocked_by_email',
  'set_pwd_blocked_by_email',
  'change_email_blocked_by_email',
];
const ALL_KEYS = BLOCKED_KEYS.concat([
  'email_service_not_configured_card',
  'email_view_config_help',
]);

const ACCOUNT_VUE = read('src/api/frontend/app/src/views/AccountView.vue');
const ZH = JSON.parse(read('src/api/frontend/shell/locales/zh/app.json'));
const EN = JSON.parse(read('src/api/frontend/shell/locales/en/app.json'));

console.log('Issue #5236 账号页邮箱未配置降级 — 静态断言测试\n');

// ── 统一提示函数 ──
const HELPER = slice(ACCOUNT_VUE, 'const EMAIL_CONFIG_HELP_URL', 'function showResetPassword(');

test('存在统一提示函数 showEmailNotConfiguredToast(msgKey)', () => {
  assert.ok(/function showEmailNotConfiguredToast\(msgKey\)/.test(HELPER), '缺少 showEmailNotConfiguredToast');
  assert.ok(HELPER.indexOf("t(msgKey)") >= 0, '未按传入的文案键取文案');
});

test('提示函数沿用 showToast(msg, desc, 6000, {text,url}) 四参约定', () => {
  assert.ok(HELPER.indexOf('G.app.showToast(') >= 0, '未调用 G.app.showToast');
  assert.ok(/G\.app\.showToast\(\s*t\(msgKey\),\s*t\('email_not_configured_hint'\),\s*6000,\s*\{/.test(HELPER),
    'showToast 第二参 desc 必须传非空 email_not_configured_hint（否则 showToast 丢弃深链）');
  assert.ok(HELPER.indexOf("text: t('email_view_config_help')") >= 0, '缺少链接文案 email_view_config_help');
  assert.ok(HELPER.indexOf(HELP_URL) >= 0, '缺少配置帮助深链 ' + HELP_URL);
});

// ── 三入口接线 ──
const RESET = slice(ACCOUNT_VUE, 'function showResetPassword(', 'function showSetPassword(');
const SET = slice(ACCOUNT_VUE, 'function showSetPassword(', 'function changeEmailErrText(');
const CHANGE = slice(ACCOUNT_VUE, 'function showChangeEmail(', 'function showDeleteAccount(');

test('showResetPassword 的 emailConfigured===false 分支用 reset_pwd_blocked_by_email', () => {
  assert.ok(RESET.indexOf("showEmailNotConfiguredToast('reset_pwd_blocked_by_email')") >= 0,
    'showResetPassword 未接 reset_pwd_blocked_by_email');
});

test('showResetPassword 保留 !email / email_deliverable===false 的 set_password_needs_email 分支', () => {
  assert.ok(RESET.indexOf('profile.value.email_deliverable === false') >= 0, '不可投递判断被移除');
  assert.ok(RESET.indexOf("G.app.showToast(t('set_password_needs_email'))") >= 0,
    'set_password_needs_email 分支被改写');
});

test('showSetPassword 用 set_pwd_blocked_by_email', () => {
  assert.ok(SET.indexOf("showEmailNotConfiguredToast('set_pwd_blocked_by_email')") >= 0,
    'showSetPassword 未接 set_pwd_blocked_by_email');
});

test('showChangeEmail 用 change_email_blocked_by_email', () => {
  assert.ok(CHANGE.indexOf("showEmailNotConfiguredToast('change_email_blocked_by_email')") >= 0,
    'showChangeEmail 未接 change_email_blocked_by_email');
});

test('三入口不再退回通用 email_not_configured toast', () => {
  [RESET, SET, CHANGE].forEach((region) => {
    assert.ok(region.indexOf("t('email_not_configured')") < 0, '仍有通用 email_not_configured 提示');
  });
});

// ── 邮箱卡降级 ──
const EMAIL_CARD = slice(ACCOUNT_VUE, '<!-- 邮箱管理（Issue #5236', '<!-- 第三方账号 -->');

test('邮箱卡不再用 v-if="emailConfigured !== false" 整块隐藏', () => {
  assert.ok(EMAIL_CARD.indexOf('v-if="emailConfigured !== false"') < 0, '邮箱卡仍整块隐藏');
});

test('未配置时渲染降级说明卡 email_service_not_configured_card', () => {
  assert.ok(/v-if="emailConfigured === false"/.test(EMAIL_CARD), '缺少未配置降级分支');
  assert.ok(EMAIL_CARD.indexOf("t('email_service_not_configured_card')") >= 0, '缺少降级说明文案');
});

test('降级卡带同一配置帮助深链与链接文案', () => {
  assert.ok(/:href="EMAIL_CONFIG_HELP_URL"/.test(EMAIL_CARD), '降级卡缺少配置帮助深链（应复用 EMAIL_CONFIG_HELP_URL）');
  assert.ok(EMAIL_CARD.indexOf("t('email_view_config_help')") >= 0, '降级卡缺少链接文案');
});

test('已配置态仍展示原邮箱与换绑按钮', () => {
  assert.ok(/<template v-else>/.test(EMAIL_CARD), '缺少已配置正常分支');
  assert.ok(EMAIL_CARD.indexOf('@click="showChangeEmail"') >= 0, '已配置态换绑按钮丢失');
  assert.ok(EMAIL_CARD.indexOf('betaEmailSynced') >= 0, '内测同步提示丢失');
});

// ── locale 键齐备 ──
test('zh/en 均包含 5 个专用键（5 键齐备）', () => {
  ALL_KEYS.forEach((k) => {
    assert.ok(typeof ZH.account[k] === 'string' && ZH.account[k].length > 0, 'zh 缺 ' + k);
    assert.ok(typeof EN.account[k] === 'string' && EN.account[k].length > 0, 'en 缺 ' + k);
  });
});

test('AccountView.vue 引用全部 5 个专用键（0 死键）', () => {
  ALL_KEYS.forEach((k) => {
    assert.ok(ACCOUNT_VUE.indexOf("'" + k + "'") >= 0, 'AccountView.vue 未引用 ' + k);
  });
});

console.log('\n结果: ' + passed + ' passed, ' + failed + ' failed');
if (failed > 0) process.exit(1);