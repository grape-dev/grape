const assert = require('assert');
const fs = require('fs');
const path = require('path');

const APP = path.join(__dirname, '..', '..', 'src', 'api', 'frontend', 'shell', 'js', 'app.js');
const RELAY = path.join(__dirname, '..', '..', 'src', 'api', 'frontend', 'shell', 'oauth-popup-callback.html');
const VUE = path.join(__dirname, '..', '..', 'src', 'api', 'frontend', 'app', 'src', 'pages', 'BetaApply.vue');

const app = fs.readFileSync(APP, 'utf8');
const relay = fs.readFileSync(RELAY, 'utf8');
const vue = fs.readFileSync(VUE, 'utf8');

let checks = 0;
function ok(name, cond) {
  checks++;
  assert.ok(cond, name);
}

ok('verify 发起带 popup=true', /mode=verify&popup=true/.test(app));
ok('verify 弹窗用命名窗 baVerifyOAuth', /window\.open\([^)]*'baVerifyOAuth'/.test(app));
const openCall = app.match(/window\.open\(([^)]*)\)/g) || [];
const verifyOpen = openCall.map(c => c.replace(/\s+/g, ' ')).filter(c => c.includes('baVerifyOAuth'));
ok('verify 弹窗是 named window', verifyOpen.length === 1);
ok('verify 弹窗不带 noopener（参数级）', verifyOpen.every(c => !/noopener/.test(c)));

ok('监听 message 事件', /addEventListener\("message"|addEventListener\('message'/.test(app));
ok('只认 action=verify', /d2\.action !== "verify"|d\.action !== 'verify'/.test(app));
ok('凭据入 sessionStorage ba_verify_token', /sessionStorage\.setItem\("ba_verify_token"|sessionStorage\.setItem\('ba_verify_token'/.test(app));
ok('消息到达后调 _baRestoreVerifyInModal', /_baRestoreVerifyInModal\(\)/.test(app));

ok('URL 兜底消费用 URLSearchParams（单次解码口径）',
   /var sp = new URLSearchParams\(window\.location\.search\);\s*var tok = sp\.get\(['"]verify_token['"]\)/.test(app));

ok('弹窗未开时 no-op（保 stash）', /if \(!sel \|\| !inp\) return;/.test(app));
ok('回填后清 stash（防重放）', /removeItem\("ba_verify_token"\)|removeItem\('ba_verify_token'/.test(app));

ok('中继页有 verify_token 分支', /params\.get\('verify_token'\)/.test(relay));
ok('中继页 verify 分支不再 safeDecode（单次编码口径）', !/safeDecode\(params\.get\('verify_login'\)\)/.test(relay));

ok('submitBetaApply 带 verifyToken', /verifyToken: _baVerifyToken \|\| ''/.test(app));

ok('B 档 token 取自 localStorage', /localStorage\.getItem\('token'\)/.test(vue));
ok('B 档请求带 Authorization Bearer', /'Authorization': 'Bearer ' \+ token/.test(vue));
ok('B 档消费走 r.ok 单一 Response 契约', /if \(r\.ok\) \{[\s\S]{0,80}r\.json\(\)/.test(vue));
ok('B 档不再引用不存在的 window.API 桥', !/window\.API/.test(vue));

console.log(`test_issue_6300_modal_verify_relay: ${checks} checks passed`);
