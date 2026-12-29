/*
 * Issue #8503 —— 登录页 signup_closed 提示收敛为轻量 toast 的回归测试
 *
 * 运行：node tests/js/test_issue4468_signup_closed_prompt.js
 *
 * 背景：关闭自助注册时登录页原先把 ?oauth_error=signup_closed 渲染成整屏遮罩弹窗
 * （#signupClosedModal），遮住登录入口。现在该分支只走 6s toast，登录表单与其他登录方式
 * 保持可用；白名单引导、通用错误码、回调参数无效分支保持不变。
 *
 * 验证点（每条都能红能绿）：
 *   T1 signup_closed → 只弹 toast（I18N key），不建任何 DOM 节点、不出现遮罩
 *   T2 WHITELIST:<provider> 仍走白名单引导，不弹 toast
 *   T3 auth_failed 等通用错误码仍走 toast，不建 DOM
 *   T4 回调参数解码失败仍走 invalid_param toast
 *   T5 整屏遮罩死代码已删除（无 _showSignupClosedGuidance、无 signupClosedModal）
 *   T6 zh/en 语言包：signup_closed 收敛为短文案，废弃 key 已删除，中英文案语义一致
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

function sandbox(opts) {
  opts = opts || {};
  const toasts = [];
  const whitelist = [];
  const dom = { created: [], appended: [] };
  const doc = {
    createElement: function (tag) {
      dom.created.push(tag);
      return {
        tagName: tag, id: '', style: { cssText: '' }, innerHTML: '',
        appendChild: function () {}, remove: function () {},
        addEventListener: function () {}
      };
    },
    body: { appendChild: function (el) { dom.appended.push(el); } },
    getElementById: function () { return null; }
  };
  const I18N = opts.i18n === null ? undefined : { t: function (k) { return '[' + k + ']'; } };
  const runner = new Function(
    '__env',
    'var window = __env.window, document = __env.document, I18N = __env.I18N,'
    + ' showToast = __env.showToast, _safeDecodeParam = __env.safeDecode,'
    + ' _showWhitelistGuidance = __env.whitelistGuidance, _langSafe = __env.langSafe;\n'
    + extractFn(APP, '_handleOAuthErrorParam') + '\n'
    + 'return {handleErr: _handleOAuthErrorParam};'
  );
  const api = runner({
    window: { location: { href: 'https://grape.test/', pathname: opts.lang === 'en' ? '/en/' : '/' } },
    document: doc,
    I18N: I18N,
    showToast: function (msg) { toasts.push(msg); },
    safeDecode: function (v) {
      if (opts.badDecode) return null;
      return v;
    },
    whitelistGuidance: function (platform, ticket) { whitelist.push([platform, ticket]); },
    langSafe: function () { return opts.lang === 'en' ? 'en' : 'zh'; }
  });
  return { api: api, toasts: toasts, whitelist: whitelist, dom: dom };
}

function params(obj) {
  return { get: function (k) { return Object.prototype.hasOwnProperty.call(obj, k) ? obj[k] : null; } };
}

// ---------------------------------------------------------------- T1
{
  const env = sandbox();
  env.api.handleErr(params({ oauth_error: 'signup_closed' }));
  ok(env.dom.appended.length === 0, 'T1 signup_closed 不应再创建整屏遮罩节点');
  ok(env.dom.created.length === 0, 'T1 signup_closed 不应创建任何 DOM 节点');
  ok(env.toasts.length === 1, 'T1 signup_closed 应只弹一次 toast: ' + JSON.stringify(env.toasts));
  ok(env.toasts[0] === '[app.login.oauth_error_signup_closed]',
     'T1 toast 文案未走 i18n key: ' + env.toasts[0]);
}

// ---------------------------------------------------------------- T2
{
  const env = sandbox();
  env.api.handleErr(params({ oauth_error: 'WHITELIST:gitcode:alice' }));
  ok(env.whitelist.length === 1, 'T2 白名单分支应仍走引导弹窗');
  ok(env.whitelist[0][0] === 'gitcode' && env.whitelist[0][1] === 'alice',
     'T2 白名单引导参数丢失: ' + JSON.stringify(env.whitelist[0]));
  ok(env.toasts.length === 0, 'T2 白名单分支不应弹 toast');
  ok(env.dom.appended.length === 0, 'T2 白名单分支由引导函数自己建节点');
}

// ---------------------------------------------------------------- T3
{
  const env = sandbox();
  env.api.handleErr(params({ oauth_error: 'auth_failed' }));
  ok(env.dom.appended.length === 0, 'T3 通用错误码不应建遮罩节点');
  ok(env.toasts.length === 1, 'T3 通用错误码应保持 toast');
  ok(env.toasts[0] === '[app.login.oauth_error_auth_failed]', 'T3 toast 文案不对: ' + env.toasts[0]);
}

// ---------------------------------------------------------------- T4
{
  const env = sandbox({ badDecode: true });
  env.api.handleErr(params({ oauth_error: '100%' }));
  ok(env.toasts.length === 1, 'T4 回调参数无效应弹 toast');
  ok(env.toasts[0] === '[app.login.oauth_error_invalid_param]', 'T4 参数无效 toast 文案不对: ' + env.toasts[0]);
  ok(env.dom.appended.length === 0, 'T4 参数无效不应建遮罩节点');
}

// ---------------------------------------------------------------- T5
{
  ok(APP.indexOf('_showSignupClosedGuidance') < 0, 'T5 整屏遮罩函数 _showSignupClosedGuidance 仍有残留');
  ok(APP.indexOf('signupClosedModal') < 0, 'T5 整屏遮罩节点 #signupClosedModal 仍有残留');
  ok(APP.indexOf('signup_closed_title') < 0, 'T5 废弃 key signup_closed_title 仍被引用');
  ok(APP.indexOf('signup_closed_hint') < 0, 'T5 废弃 key signup_closed_hint 仍被引用');
}

// ---------------------------------------------------------------- T6
{
  const packs = {};
  for (const lang of ['zh', 'en']) {
    const raw = fs.readFileSync(path.join(SHELL, 'locales', lang, 'app.json'), 'utf8');
    const data = JSON.parse(raw)['login'];
    packs[lang] = data;
    ok(!!data['oauth_error_signup_closed'], 'T6 ' + lang + ' 缺少 oauth_error_signup_closed');
    ok(!data['signup_closed_title'], 'T6 ' + lang + ' 废弃 key signup_closed_title 未删除');
    ok(!data['signup_closed_hint'], 'T6 ' + lang + ' 废弃 key signup_closed_hint 未删除');
    const copy = String(data['oauth_error_signup_closed'] || '');
    ok(copy.length > 0 && copy.length <= 80, 'T6 ' + lang + ' 文案应收敛为短句: ' + copy);
    ok(copy.indexOf('暂未开放自助注册') < 0 && copy.indexOf('Self-service sign-up') < 0,
       'T6 ' + lang + ' 仍保留整屏弹窗文案: ' + copy);
    ok(copy.indexOf('白名单') < 0 && copy.toLowerCase().indexOf('allowlist') < 0,
       'T6 ' + lang + ' 文案仍在把责任推给域名/allowlist: ' + copy);
  }
  ok(packs.zh['oauth_error_signup_closed'].indexOf('请联系管理员') >= 0,
     'T6 zh 文案缺少联系管理员指引: ' + packs.zh['oauth_error_signup_closed']);
  ok(packs.en['oauth_error_signup_closed'].toLowerCase().indexOf('contact the administrator') >= 0,
     'T6 en 文案缺少联系管理员指引: ' + packs.en['oauth_error_signup_closed']);
  ok(packs.zh['oauth_error_signup_closed'].indexOf('尚未开通') >= 0,
     'T6 zh 文案未收敛为「尚未开通」: ' + packs.zh['oauth_error_signup_closed']);
  ok(packs.en['oauth_error_signup_closed'].toLowerCase().indexOf('not been activated') >= 0,
     'T6 en 文案语义未对齐 zh: ' + packs.en['oauth_error_signup_closed']);
}

console.log('PASS ' + pass + ' assertions (tests/js/test_issue4468_signup_closed_prompt.js)');