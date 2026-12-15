/*
 * Issue #6825 — 「我的项目」卡片不再把「缺推送凭据」当独立状态，也不再叠一个补绑按钮
 *
 * 运行：node tests/js/test_issue_6825_half_hosted_card.js
 *
 * 锁住的行为：
 *   1. 卡片模板不再渲染补绑按钮（不含 repos.card.bind_credential）；
 *   2. 卡片状态只认 is_hosted + webhook_state，不按 credential_missing / push_credential_health 分流；
 *   3. 补绑弹窗能力仍在（openBindModal 由 Dashboard 深链交接消费），不因删按钮而丢能力；
 *   4. zh/en repos.json 删掉随之失效的 5 个词条，且两语言键集合一致；
 *   5. 已托管徽标用 title 承载凭据结论（expired/denied/expiring_soon），不新增状态词条；
 *   6. 半截托管（webhook 已建、凭据缺）主按钮标注「托管流程未完成」，点下去是继续而非重来；
 *   7. 顶部清单条数与 check() 个数一致。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const COMMON_ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/common.json'), 'utf8'));
const DASH = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8'));

let passed = 0;
const t = fs.readFileSync(__filename, "utf8"); // 自引用：用于清单计数断言
function check(name, fn) {
  fn();
  passed += 1;
  console.log('  ✓ ' + name);
}

check('卡片模板不再渲染补绑按钮', function () {
  assert.ok(!VIEW.includes('repos.card.bind_credential'),
    '卡片不应再引用 bind_credential 词条');
  const _a = VIEW.indexOf('<!-- card-actions:start -->');
  const _b = VIEW.indexOf('<!-- card-actions:end -->');
  assert.ok(_a > 0 && _b > _a, '卡片操作区应有稳定锚点 card-actions:start/end');
  const cardBlock = VIEW.slice(_a, _b);
  assert.ok(!/openBindModal/.test(cardBlock), '卡片操作区不应再有补绑按钮的点击接线');
});

check('卡片状态只认 is_hosted + webhook_state', function () {
  const m = VIEW.match(/function repoStatusClass\(r\)\s*\{[\s\S]*?\n\}/);
  const n = VIEW.match(/function repoStatusText\(r\)\s*\{[\s\S]*?\n\}/);
  assert.ok(m && n, '应保留 repoStatusClass / repoStatusText');
  for (const [name, body] of [['repoStatusClass', m[0]], ['repoStatusText', n[0]]]) {
    assert.ok(!/credential_missing/.test(body), `${name} 不应再按 credential_missing 分流`);
    assert.ok(!/push_credential_health/.test(body), `${name} 不应再按 push_credential_health 分流`);
    assert.ok(/is_hosted/.test(body), `${name} 应以 is_hosted 为准`);
    assert.ok(/webhook_state/.test(body), `${name} 应保留 webhook 漂移判定`);
  }
  assert.ok(!/needsCredentialRepair/.test(VIEW), '不应残留 needsCredentialRepair（已无调用方）');
});

check('补绑弹窗能力仍在（Dashboard 深链交接消费）', function () {
  assert.ok(/function openBindModal/.test(VIEW), '补绑弹窗仍应存在，供详情横幅«重新绑定»使用');
  assert.ok(/_openPendingBind/.test(VIEW) && /consumeReposBind/.test(VIEW),
    '应保留 repos-bind-handoff 的消费端');
  assert.ok(/function rebindCredential/.test(DASH) && /stashReposBind/.test(DASH),
    'Dashboard 的«重新绑定»仍应交接 repo_key 给列表页');
});

check('zh/en 删掉失效词条且键集合一致', function () {
  const dead = ['bind_credential', 'status_credential_expired', 'status_credential_denied',
    'status_credential_missing', 'status_credential_expiring'];
  for (const k of dead) {
    assert.ok(!(k in (ZH.card || {})), `zh repos.card 不应再有 ${k}`);
    assert.ok(!(k in (EN.card || {})), `en repos.card 不应再有 ${k}`);
  }
  assert.deepStrictEqual(Object.keys(ZH.card).sort(), Object.keys(EN.card).sort(),
    'zh/en 卡片词条键集合必须一致');
});

check('已托管徽标用 title 承载凭据结论（词条复用补绑弹窗）', function () {
  assert.ok(/:title="repoStatusTitle\(r\)"/.test(VIEW),
    '已托管/未加入徽标应挂 title，让凭据失效结论仍可见');
  const fn = (VIEW.match(/function repoStatusTitle[\s\S]*?\n\}/) || [''])[0];
  assert.ok(fn, '应保留 repoStatusTitle 函数');
  for (const k of ['repos.bind.desc_expired', 'repos.bind.desc_denied', 'repos.bind.desc_expiring']) {
    assert.ok(fn.includes(k), 'title 应复用补绑弹窗词条 ' + k + '（不新增状态词条）');
  }
  for (const h of ['PUSH_HEALTH.EXPIRED', 'PUSH_HEALTH.DENIED', 'PUSH_HEALTH.EXPIRING_SOON']) {
    assert.ok(fn.includes(h), 'title 应覆盖凭据健康 ' + h);
  }
});

check('半截托管主按钮标注「托管流程未完成」', function () {
  assert.ok(/:title="isHalfHosted\(r\) \? t\('common.host_status_partial'\) : ''"/.test(VIEW),
    '「加入并托管」按钮应在半截托管时给出托管未完成的说明');
  const fn = (VIEW.match(/function isHalfHosted[\s\S]*?\n\}/) || [''])[0];
  assert.ok(fn, '应保留 isHalfHosted 判定');
  for (const sig of ['credential_missing', "'credential_missing'", "'partial'", "'webhook_pending'"]) {
    assert.ok(fn.includes(sig), 'isHalfHosted 应覆盖 ' + sig);
  }
  assert.ok(COMMON_ZH.host_status_partial, 'common.host_status_partial 词条必须存在');
});

check('顶部清单与 check() 数量一致', function () {
  const bullets = (t.match(/^ \* {3}\d+\. /gm) || []).length;
  const checks = (t.match(/^check\('/gm) || []).length;
  assert.strictEqual(bullets, checks, '顶部清单条数必须等于 check() 个数');
});

console.log('\nIssue #6825 半截托管卡片断言全部通过 (' + passed + ' checks)');