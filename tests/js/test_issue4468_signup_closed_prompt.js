/*
 * Issue #4468 —— 登录页 signup_closed 提示的回归测试
 *
 * 运行：node tests/js/test_issue4468_signup_closed_prompt.js
 *
 * 背景：白名单命中即放行自动建号后，signup_closed 只会在「平台未开放自助注册」的配置态
 * 出现；原实现把它当普通错误码走 6s toast，文案还写着「或域名不在白名单」，用户既没有
 * 解释也没有出路。现在走一个带内测申请入口的说明弹窗，其它错误码保持 toast。
 *
 * 验证点（每条都能红能绿）：
 *   T1 signup_closed → 建 #signupClosedModal，不再只弹 toast
 *   T2 弹窗只解释成因 + 关闭（不给「申请内测」入口：此码只在登录白名单开关关闭时出现，
 *      白名单都没启用，批准也不生效；内测入口在白名单弹窗那条路径上）
 *   T3 其它错误码（auth_failed）仍走 toast，且不建弹窗
 *   T4 zh/en 语言包：新 key 存在，且 signup_closed 文案不再把责任推给「域名/allowlist」
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const SHELL = path.join(ROOT, 'src/api/frontend/shell');
const APP = fs.readFileSync(path.join(SHELL, 'js/app.js'), 'utf8');

let pass = 0;
function ok(cond, msg) {
  assert.ok(cond, msg);
  pass++;
}

function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '未找到函数 ' + name);
  const braceStart = src.indexOf('{', src.indexOf(')', start));
  let depth = 0;
  for (let i = braceStart; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('无法配对 ' + name);
}

function sandbox() {
  const toasts = [];
  const dom = { created: [], appended: [], innerHTML: '' };
  const doc = {
    createElement: function (tag) {
      dom.created.push(tag);
      const el = {
        tagName: tag, id: '', style: { cssText: '' }, innerHTML: '',
        appendChild: function () {}, remove: function () {},
        addEventListener: function () {}
      };
      Object.defineProperty(el, 'innerHTML', {
        get: function () { return dom.innerHTML; },
        set: function (v) { dom.innerHTML = v; }
      });
      return el;
    },
    body: { appendChild: function (el) { dom.appended.push(el); } },
    getElementById: function () { return null; }
  };
  const I18N = { t: function (k) { return '[' + k + ']'; }, getLang: function () { return 'zh'; } };
  const runner = new Function(
    '__env',
    'var window = __env.window, document = __env.document, I18N = __env.I18N,'
    + ' showToast = __env.showToast, _safeDecodeParam = __env.safeDecode,'
    + ' _showWhitelistGuidance = __env.whitelistGuidance;\n'
    + extractFn(APP, '_showSignupClosedGuidance') + '\n'
    + extractFn(APP, '_handleOAuthErrorParam') + '\n'
    + 'return {handleErr: _handleOAuthErrorParam};'
  );
  const api = runner({
    window: { location: { href: 'https://grape.test/', pathname: '/' } },
    document: doc,
    I18N: I18N,
    showToast: function (msg) { toasts.push(msg); },
    safeDecode: function (v) { return v; },
    whitelistGuidance: function () {}
  });
  return { api: api, toasts: toasts, dom: dom };
}

function params(obj) {
  return { get: function (k) { return Object.prototype.hasOwnProperty.call(obj, k) ? obj[k] : null; } };
}

// ---------------------------------------------------------------- T1
{
  const env = sandbox();
  env.api.handleErr(params({ oauth_error: 'signup_closed' }));
  ok(env.dom.appended.length === 1, 'T1 未创建弹窗 DOM');
  ok(env.dom.appended[0].id === 'signupClosedModal', 'T1 弹窗 id 不对: ' + env.dom.appended[0].id);
  ok(env.toasts.length === 0, 'T1 不应再走 toast: ' + JSON.stringify(env.toasts));
}

// ---------------------------------------------------------------- T2
{
  const env = sandbox();
  env.api.handleErr(params({ oauth_error: 'signup_closed' }));
  const html = env.dom.innerHTML;
  ok(html.indexOf('/static/beta-apply.html') < 0,
     'T2 此码只在白名单开关关闭时出现，不应给内测申请入口');
  ok(html.indexOf("document.getElementById('signupClosedModal').remove()") >= 0,
     'T2 弹窗缺少按 id 移除自身的关闭按钮');
  ok(html.indexOf('contact the administrator') < 0 && html.indexOf('联系管理员') < 0,
     'T2 文案是 i18n key，不应写死中文/英文提示');
  ok(html.indexOf('[app.login.signup_closed_title]') >= 0, 'T2 标题未走 I18N key');
  ok(html.indexOf('[app.login.oauth_error_signup_closed]') >= 0, 'T2 说明未走服务端错误码的 I18N key');
  ok(html.indexOf('[app.login.signup_closed_hint]') >= 0, 'T2 缺少行动指引文案');
}

// ---------------------------------------------------------------- T3
{
  const env = sandbox();
  env.api.handleErr(params({ oauth_error: 'auth_failed' }));
  ok(env.dom.appended.length === 0, 'T3 其它错误码不应建弹窗');
  ok(env.toasts.length === 1, 'T3 其它错误码应保持 toast');
  ok(env.toasts[0] === '[app.login.oauth_error_auth_failed]', 'T3 toast 文案不对: ' + env.toasts[0]);
}

// ---------------------------------------------------------------- T4
{
  for (const lang of ['zh', 'en']) {
    const raw = fs.readFileSync(path.join(SHELL, 'locales', lang, 'app.json'), 'utf8');
    const data = JSON.parse(raw)['login'];
    ok(!!data['signup_closed_title'], 'T4 ' + lang + ' 缺少 signup_closed_title');
    ok(!!data['signup_closed_hint'], 'T4 ' + lang + ' 缺少 signup_closed_hint');
    const copy = String(data['oauth_error_signup_closed'] || '');
    ok(copy.length > 0, 'T4 ' + lang + ' 缺少 oauth_error_signup_closed');
    ok(copy.indexOf('域名不在白名单') < 0 && copy.toLowerCase().indexOf('allowlist') < 0,
       'T4 ' + lang + ' 文案仍在把责任推给域名/allowlist: ' + copy);
  }
}

console.log('PASS ' + pass + ' assertions (tests/js/test_issue4468_signup_closed_prompt.js)');