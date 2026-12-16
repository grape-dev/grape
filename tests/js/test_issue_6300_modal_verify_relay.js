/*
 * Issue #6300 — 登录页申请内测弹窗「自动回填」链路的源级守卫
 *
 * 运行：node tests/js/test_issue_6300_modal_verify_relay.js
 *
 * 锁住的行为（本单历史上两次「回填静默失效」，故锁源码结构）：
 *   1. baVerifyAccount 以 mode=verify&popup=true 发起并 window.open 到
 *      named 窗口「baVerifyOAuth」——不带 noopener（noopener 会把
 *      window.opener 置 null，中继页 postMessage 回传静默丢失）；
 *   2. 消息钩子 _baHookVerifyMessage 监听 'message'，只认
 *      type=oauth_result + action=verify + success，凭据/账号写入
 *      sessionStorage（ba_verify_token/provider/login）后调
 *      _baRestoreVerifyInModal 原地回填；
 *   3. URL 兜底消费 _baConsumeVerifyParams 用 URLSearchParams 统一单次
 *      解码（与 SPA BetaApply.vue 同口径；正则原串不解码会把 %3D/%40
 *      残码带进 verify_token 判 malformed）；
 *   4. _baRestoreVerifyInModal 在弹窗未开时是 no-op（stash 保留）、
 *      成功回填后清 stash（防刷新重放）；
 *   5. oauth-popup-callback.html 有 verify_token 分支（action=verify
 *      postMessage 回 opener）；
 *   6. 提交体带 verifyToken（app.submitBetaApply payload）。
 */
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

// 1. 弹窗发起：popup=true + named window + 无 noopener
ok('verify 发起带 popup=true', /mode=verify&popup=true/.test(app));
ok('verify 弹窗用命名窗 baVerifyOAuth', /window\.open\([^)]*'baVerifyOAuth'/.test(app));
// 参数级断言：解析每个 window.open 调用的实参，单行/跨行写法都覆盖
const openCall = app.match(/window\.open\(([^)]*)\)/g) || [];
const verifyOpen = openCall.map(c => c.replace(/\s+/g, ' ')).filter(c => c.includes('baVerifyOAuth'));
ok('verify 弹窗是 named window', verifyOpen.length === 1);
ok('verify 弹窗不带 noopener（参数级）', verifyOpen.every(c => !/noopener/.test(c)));

// 2. postMessage 消费钩子
ok('监听 message 事件', /addEventListener\("message"|addEventListener\('message'/.test(app));
ok('只认 action=verify', /d2\.action !== "verify"|d\.action !== 'verify'/.test(app));
ok('凭据入 sessionStorage ba_verify_token', /sessionStorage\.setItem\("ba_verify_token"|sessionStorage\.setItem\('ba_verify_token'/.test(app));
ok('消息到达后调 _baRestoreVerifyInModal', /_baRestoreVerifyInModal\(\)/.test(app));

// 3. URL 兜底消费用 URLSearchParams（单次解码口径）
ok('URL 兜底消费用 URLSearchParams（单次解码口径）',
   /var sp = new URLSearchParams\(window\.location\.search\);\s*var tok = sp\.get\(['"]verify_token['"]\)/.test(app));

// 4. 弹窗未开 no-op + 回填后清 stash
ok('弹窗未开时 no-op（保 stash）', /if \(!sel \|\| !inp\) return;/.test(app));
ok('回填后清 stash（防重放）', /removeItem\("ba_verify_token"\)|removeItem\('ba_verify_token'/.test(app));

// 5. 中继页 verify 分支
ok('中继页有 verify_token 分支', /params\.get\('verify_token'\)/.test(relay));
ok('中继页 verify 分支不再 safeDecode（单次编码口径）', !/safeDecode\(params\.get\('verify_login'\)\)/.test(relay));

// 6. 提交体带 verifyToken
ok('submitBetaApply 带 verifyToken', /verifyToken: _baVerifyToken \|\| ''/.test(app));

// 7. SPA 申请页的 B 档取身份路径：token 来源 + Bearer 头 + Response 契约
ok('B 档 token 取自 localStorage', /localStorage\.getItem\('token'\)/.test(vue));
ok('B 档请求带 Authorization Bearer', /'Authorization': 'Bearer ' \+ token/.test(vue));
ok('B 档消费走 r.ok 单一 Response 契约', /if \(r\.ok\) \{[\s\S]{0,80}r\.json\(\)/.test(vue));
ok('B 档不再引用不存在的 window.API 桥', !/window\.API/.test(vue));

console.log(`test_issue_6300_modal_verify_relay: ${checks} checks passed`);
