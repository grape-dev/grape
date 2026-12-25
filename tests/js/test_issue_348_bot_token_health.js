/*
 * Issue #348 — Admin Bot Token 健康面板（源码级断言）
 *
 * D110（bot 身份归平台行）后的落点：全局单字段面板（github_bot_token + phToken 尾部 +
 * 客户端 verifyToken）已随解耦退场，面板迁到 AdminPlatforms 的平台详情：
 *   1. 每家 provider 一行 bot token 输入（password，写侧不回填、不回显任何 token 形态）
 *   2. 保存即校验：PUT /repo-platforms/{provider}/bot 内用平台 /user 验令牌，
 *      坏令牌 400 不入库 —— 客户端不再单点校验
 *   3. 校验与巡检结果落到按 provider 的状态徽标（bot_token_health / bot 状态）
 *   4. token 输入为空时不清空已存值（轮换留空=不改），清除单列走 DELETE
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(
  path.resolve(__dirname, '../../src/api/frontend/app/src/views/AdminPlatforms.vue'),
  'utf8',
);
const ROUTES = fs.readFileSync(
  path.resolve(__dirname, '../../src/domains/mgmt/admin/repo_platform_routes.py'),
  'utf8',
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('token 字段按平台渲染，且不回显任何 token 形态', function () {
  assert.ok(
    /v-model="botEdit\[current\.provider\]\.token"/.test(VIEW),
    '应有按 provider 的 bot token 输入',
  );
  const i = VIEW.indexOf('v-model="botEdit[current.provider].token"');
  const input = VIEW.slice(i - 200, i + 400);
  assert.ok(/type="password"/.test(input), 'token 输入应为 password');
  assert.ok(!/:value=/.test(input), 'token 输入不得回填已存值');
  assert.ok(!/bot_token_tail/.test(VIEW), '不应再拼接 token 尾部');
  assert.ok(!/github_bot_token/.test(VIEW), '全局单字段面板不应复活（D110 已归平台行）');
  assert.ok(
    /:disabled="!botOf\(current\)\.token_present"/.test(VIEW),
    '「已存凭据」的存在性由 token_present 表达，不靠回显',
  );
});

check('保存路径内校验令牌，坏令牌不入库', function () {
  const sb = VIEW.slice(VIEW.indexOf('async function saveBot('), VIEW.indexOf('async function clearBot('));
  assert.ok(/`\/repo-platforms\/\$\{p\.provider\}\/bot`/.test(sb), '保存应写平台 bot 子资源');
  assert.ok(/method: 'PUT'/.test(sb), '写平台 bot 用 PUT');
  assert.ok(
    /if \(\(st\.token \|\| ''\)\.trim\(\)\) body\.token = st\.token\.trim\(\)/.test(sb),
    'token 留空=不改（不清空已存值）',
  );

  const rb = ROUTES.slice(ROUTES.indexOf('def set_platform_bot('));
  const body = rb.slice(0, rb.indexOf('@router.'));
  assert.ok(/verify_token_with_scopes as _verify_scopes/.test(body), '写路径取平台鉴权校验');
  assert.ok(/_verify_scopes\(provider, body\.token\)/.test(body), '写路径内实际校验 token');
  assert.ok(/TOKEN_INVALID/.test(body), '坏令牌 400（不静默入库）');
  assert.ok(/mark_bot_status\(s, provider, "ok"\)/.test(body), '校验结果回写平台行状态');
  assert.ok(/永不回显 token/.test(body), '响应契约：只回 token_present');
});

check('结果落到按 provider 的状态徽标', function () {
  const i = VIEW.indexOf('function healthOf(p)');
  assert.ok(i > 0, '应有 healthOf');
  const b = VIEW.slice(i, i + 1200);
  assert.ok(/bot_token_health/.test(b), '状态取自 per-platform bot_token_health');
  assert.ok(/unhealthy/.test(b) && /degraded/.test(b) && /healthy/.test(b), '应区分不健康/降级/健康');
  assert.ok(/page\.health_unhealthy/.test(b) && /page\.health_healthy/.test(b), '徽标文案走 i18n');
  assert.ok(/<AGPill v-if="healthOf\(p\)"/.test(VIEW), '列表按平台出健康徽标');
  assert.ok(/<AGPill v-if="healthOf\(current\)"/.test(VIEW), '详情按平台出健康徽标');
  assert.ok(/botOf\(current\)\.status === 'active' \? 'ok' : 'warn'/.test(VIEW), 'bot 自身状态另有徽标');
});

check('清除已存 token 走 DELETE', function () {
  const cb = VIEW.slice(VIEW.indexOf('async function clearBot('), VIEW.indexOf('onMounted(load)'));
  assert.ok(/`\/repo-platforms\/\$\{p\.provider\}\/bot`/.test(cb), '清除应打同一子资源');
  assert.ok(/method: 'DELETE'/.test(cb), '清除用 DELETE');
});

console.log('\n#348 全部通过 (' + passed + '/4)');