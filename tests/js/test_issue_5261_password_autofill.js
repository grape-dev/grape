/*
 * Issue #5261 前端 — 「当前密码被浏览器自动填充成旧密码」静态断言测试
 *
 * 运行：node tests/js/test_issue_5261_password_autofill.js
 *
 * 覆盖：
 *   ① 自动填充守卫 attachPwdAutofillGuard：挂载置空、受信输入 / 首个 input 早于 focus /
 *      挂载后巡检三重判据、一键清空（程序化置空屏蔽自身 input 事件）；
 *   ② 改密弹窗：提示条挂载点、守卫接线、提交 gate（未受信输入 → please_fill_all），
 *      且 gate 必须早于 POST /auth/change-password（不得先把旧密码提交出去）；
 *   ③ 改密失败：PASSWORD_INVALID 按码引导（err_password_autofill），无码回退 message；
 *   ④ 同族对齐：改邮箱二次认证密码框、查看明文凭据密码框复用同一守卫（不改提交条件）；
 *   ⑤ zh/en locale 三键齐备且与 Vue DEFAULTS 兜底串一致。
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

console.log('Issue #5261 改密弹窗自动填充守卫 — 静态断言测试\n');

const VUE = read('src/api/frontend/app/src/views/AccountView.vue');
const ZH = read('src/api/frontend/shell/locales/zh/app.json');
const EN = read('src/api/frontend/shell/locales/en/app.json');

function slice(src, startMark, endMark) {
  const i = src.indexOf(startMark);
  assert.ok(i >= 0, '找不到起始锚点: ' + startMark);
  const j = src.indexOf(endMark, i + startMark.length);
  assert.ok(j > i, '找不到结束锚点: ' + endMark);
  return src.slice(i, j);
}

// 守卫实现本体
const GUARD = slice(VUE, 'function attachPwdAutofillGuard(', '// ── 密码/邮箱弹窗组 ──');
// 改密弹窗全量（含标记、接线、gate、成功与失败分支）
const CHANGE_PWD = slice(VUE, 'function showChangePassword() {', 'function showResetPassword() {');
// 改邮箱二次认证因子渲染
const CE_FACTOR = slice(VUE, 'function renderChangeEmailFactor(', 'function showChangeEmail(');
// 查看明文凭据弹窗（打开逻辑）
const REVEAL_OPEN = slice(VUE, 'function onRevealClick(', 'function doReveal()');
// DEFAULTS 兜底表
const DEFAULTS = slice(VUE, 'const DEFAULTS = {', 'function esc(');

function hasKey(jsonText, key) {
  return new RegExp('"' + key + '":\\s*"').test(jsonText);
}

// ── ① 守卫本体 ──
test('守卫存在且挂载即置空输入框', () => {
  assert.ok(GUARD.includes('input.value = \'\''), '缺少挂载置空（input.value = \'\'）');
  assert.ok(/function attachPwdAutofillGuard\(input, opts\)/.test(GUARD),
    '守卫签名应为 (input, opts)');
});

test('守卫三重自动填充判据齐备', () => {
  assert.ok(GUARD.includes('ev.isTrusted === true'), '缺少 isTrusted 判据');
  assert.ok(GUARD.includes('state.focused'), '缺少「首个 input 早于用户 focus」判据');
  assert.ok(/function probe\(\)/.test(GUARD) && GUARD.includes('setTimeout(probe,'),
    '缺少代填不派发 input 时的巡检补判定');
});

test('受信输入判定为 typed、代填判定为 autoFilled（互斥）', () => {
  const trusted = slice(GUARD, 'if (trusted && state.focused) {', '} else if (input.value) {');
  assert.ok(trusted.includes('state.typed = true'), '受信输入未置 typed');
  assert.ok(trusted.includes('state.autoFilled = false'), '受信输入未收起提示');
  const fill = slice(GUARD, '} else if (input.value) {', 'sync()\n    paint()');
  assert.ok(fill.includes('state.autoFilled = true'), '代填未置 autoFilled');
  assert.ok(fill.includes('state.typed = false'), '代填不得被当作用户输入');
});

test('一键清空：程序化置空 + 屏蔽自身 input 事件 + 焦点回到输入框', () => {
  const clear = slice(GUARD, 'function clearField() {', 'state.clear = clearField');
  assert.ok(clear.includes('state.muting = true'), '清空未屏蔽自身 input 事件');
  assert.ok(clear.includes('input.value = \'\''), '清空未置空输入框');
  assert.ok(clear.includes('state.typed = false'), '清空后 typed 未复位');
  assert.ok(clear.includes('input.focus()'), '清空后未把焦点交回输入框');
  assert.ok(/if \(state.muting\) return/.test(GUARD), 'input 监听未跳过程序化置空');
});

test('提示条由 i18n 文案渲染并带一键清空入口', () => {
  assert.ok(GUARD.includes("t('autofill_password_hint')"), '提示文案未走 i18n');
  assert.ok(GUARD.includes("t('autofill_clear')"), '清空入口未走 i18n');
  assert.ok(GUARD.includes('data-pwd-clear'), '缺少一键清空锚点');
});

// ── ② 改密弹窗接线与提交 gate ──
test('改密弹窗当前密码框有提示条挂载点并挂守卫', () => {
  assert.ok(CHANGE_PWD.includes('id="cpCurrHint"'), '缺少提示条挂载点 #cpCurrHint');
  assert.ok(/attachPwdAutofillGuard\(root\.querySelector\('#cpCurr'\)/.test(CHANGE_PWD),
    '改密弹窗未给 #cpCurr 挂守卫');
  assert.ok(/hintEl: root\.querySelector\('#cpCurrHint'\)/.test(CHANGE_PWD),
    '守卫未接提示条挂载点');
});

test('提交 gate 先于 POST：未受信输入不提交旧密码', () => {
  const gateAt = CHANGE_PWD.indexOf('if (!cpGuard.typed)');
  const postAt = CHANGE_PWD.indexOf("G.API.post('/auth/change-password'");
  assert.ok(gateAt > 0, '缺少提交 gate（!cpGuard.typed）');
  assert.ok(postAt > 0, '找不到改密 POST');
  assert.ok(gateAt < postAt, 'gate 必须在 POST 之前，否则旧密码已被提交');
  const gate = CHANGE_PWD.slice(gateAt, gateAt + 160);
  assert.ok(gate.includes("t('please_fill_all')"), 'gate 未提示「请填写完整」');
  assert.ok(gate.includes('return'), 'gate 未中断提交');
});

test('改密失败：PASSWORD_INVALID 按码引导、无码回退 message', () => {
  const catchBlock = slice(CHANGE_PWD, '.catch(function (e) {', 'const forgot = root.querySelector');
  assert.ok(catchBlock.includes("code === 'PASSWORD_INVALID'"), '未按 error_code 区分失败原因');
  assert.ok(catchBlock.includes("t('err_password_autofill')"), '未给自动填充引导文案');
  assert.ok(/e\.detail && e\.detail\.error_code/.test(catchBlock), '未兜住 detail.error_code 形态');
  assert.ok(/e\.message/.test(catchBlock), '无码时未回退原 message');
});

// ── ③ 同族弹窗 ──
test('改邮箱二次认证密码框复用同一守卫（提示 + 清空，不改提交条件）', () => {
  assert.ok(CE_FACTOR.includes('id="ceCurPwdHint"'), '缺少 #ceCurPwdHint 挂载点');
  assert.ok(/attachPwdAutofillGuard\(host\.querySelector\('#ceCurPwd'\)/.test(CE_FACTOR),
    '二次认证密码框未挂守卫');
  assert.ok(CE_FACTOR.includes("autocomplete=\"current-password\""), 'autocomplete 语义被改动');
});

test('查看明文凭据弹窗复用守卫（打开时接线 + 一键清空 + 提示条）', () => {
  assert.ok(VUE.includes('ref="revealPwdEl"'), '密码框缺少 ref');
  assert.ok(/attachPwdAutofillGuard\(revealPwdEl\.value/.test(REVEAL_OPEN),
    '打开弹窗时未接线守卫');
  assert.ok(REVEAL_OPEN.includes('revealModal.autoFilled'), '未回写自动填充状态');
  assert.ok(VUE.includes('@click="clearRevealPassword"'), '提示条缺少一键清空入口');
  assert.ok(/function clearRevealPassword\(\)/.test(VUE), '缺少 clearRevealPassword 实现');
  assert.ok(/revealModal\.autoFilled: false/.test(VUE) ||
    /autoFilled: false/.test(VUE), '弹窗状态缺少 autoFilled 字段');
});

test('autocomplete 语义保持（不以 autocomplete=off 作为唯一手段）', () => {
  assert.ok(!/autocomplete="off"/.test(VUE), '不得用 autocomplete=off 作为唯一手段');
  const cpCurrLine = slice(CHANGE_PWD, 'id="cpCurr"', '</div>');
  assert.ok(cpCurrLine.includes('autocomplete="current-password"'), '当前密码框语义被改动');
  assert.ok(CHANGE_PWD.includes('id="cpNew" class="kb-input" autocomplete="new-password"'),
    '新密码框语义被改动');
});

// ── ④ i18n ──
test('zh/en locale 三键齐备且文案非空', () => {
  for (const key of ['autofill_password_hint', 'autofill_clear', 'err_password_autofill']) {
    assert.ok(hasKey(ZH, key), 'zh 缺少 key: ' + key);
    assert.ok(hasKey(EN, key), 'en 缺少 key: ' + key);
  }
  assert.ok(hasKey(ZH, 'autofill_password_hint') && !/"autofill_password_hint":\s*""/.test(ZH),
    'zh 文案不得为空');
});

test('Vue DEFAULTS 兜底串与 locale 键齐备', () => {
  for (const key of ['autofill_password_hint', 'autofill_clear', 'err_password_autofill']) {
    assert.ok(new RegExp(key + ':').test(DEFAULTS), 'DEFAULTS 缺少兜底 key: ' + key);
  }
});

test('百度/英文用户不会看到中文兜底（en 文案不含中文）', () => {
  const enBlock = slice(EN, '"autofill_password_hint"', '"oauth_auth"');
  assert.ok(!/[\u4e00-\u9fff]/.test(enBlock), 'en 语言包含中文字符');
});

console.log('\n' + (failed === 0 ? 'ALL PASS' : 'FAILED') + ': ' + passed + ' passed, ' + failed + ' failed');
process.exit(failed === 0 ? 0 : 1);