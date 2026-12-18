/*
 * Issue #6768 — 移除「我的项目」列表页「解除托管」入口，能力收敛到项目设置页并加二次确认
 *
 * 运行：node tests/js/test_issue_6768_unhost_entry.js
 *
 * 锁住的行为（清单与 check() 一一对应，增删断言时同步本清单）：
 *   1. #repos 列表页不再渲染「解除托管」按钮与帮助入口，也不再接线解除托管；
 *   2. zh/en repos.json 不再保留 unhost_btn / unhost_help_link，且键集合一致；
 *   3. 项目设置页解除托管仍复用 /repos/remove，并带 repo_key/provider 做同名仓跨平台隔离；
 *   4. 项目设置页解除托管走 showConfirm（取消/确认），不要求输入完整仓库名（与 dev 口径一致）；
 *   5. 确认文案先讲清后果：confirm_remove 覆盖清空范围 + 不可恢复 + 谨慎操作；
 *   6. zh/en 的 unhost_warning 覆盖完整影响范围（与 FAQ 指向一致）；
 *   7. FAQ 源文件与生成的 help.html 均只声明「项目设置」入口，且不再要求输入仓库名；
 *   8. showPrompt 的全部插值（title/placeholder/value/取消与确认文案）均经 _esc；
 *   9. FAQ 与实现同口径：只说「在确认弹窗里核对」，不再指人去读被弹窗遮住的区块警告；
 *  10. 本清单条数与 check() 个数一致（防「注释与代码脱节」复发）。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const SELF = fs.readFileSync(__filename, 'utf8');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'),
  'utf8'
);
const APP_JS = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/js/app.js'),
  'utf8'
);
const SETTINGS = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/SettingsView.vue'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8')
);
const ZH_SETTINGS = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/settings.json'), 'utf8')
);
const EN_SETTINGS = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/settings.json'), 'utf8')
);
const EN = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8')
);
const FAQ = fs.readFileSync(path.join(ROOT, 'help/usage/faq.md'), 'utf8');
const HELP_HTML = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/help.html'),
  'utf8'
);

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}
function q14Section(text) {
  const start = text.indexOf('### Q14');
  if (start < 0) return '';
  const next = text.indexOf('\n### ', start + 1);
  return next < 0 ? text.slice(start) : text.slice(start, next);
}
function collectKeys(obj, prefix) {
  const out = [];
  Object.keys(obj).forEach(function (k) {
    const p = prefix ? prefix + '.' + k : k;
    out.push(p);
    if (obj[k] && typeof obj[k] === 'object' && !Array.isArray(obj[k])) {
      out.push.apply(out, collectKeys(obj[k], p));
    }
  });
  return out.sort();
}

check('列表页不再渲染解除托管按钮与帮助入口', function () {
  assert.ok(!/project-card-btn-danger/.test(VIEW), '列表页不应残留 danger 解除托管按钮样式');
  assert.ok(!/unhostRepo/.test(VIEW), '列表页不应残留 unhostRepo 接线');
  assert.ok(!/unhostingRepo/.test(VIEW), '列表页不应残留 unhostingRepo 状态');
  assert.ok(!/unhostHelpUrl/.test(VIEW), '列表页不应残留 unhostHelpUrl 常量');
  assert.ok(!/unhost_help_link/.test(VIEW), '列表页不应残留帮助入口文案');
  assert.ok(!/repos\.managed\.unhost_btn/.test(VIEW), '列表页不应残留解除托管按钮文案');
});

check('zh/en repos.json 删除列表入口词条且键集合一致', function () {
  assert.ok(!('unhost_btn' in ZH.managed), 'zh managed 不应保留 unhost_btn');
  assert.ok(!('unhost_btn' in EN.managed), 'en managed 不应保留 unhost_btn');
  assert.ok(!('unhost_help_link' in ZH.lobby), 'zh lobby 不应保留 unhost_help_link');
  assert.ok(!('unhost_help_link' in EN.lobby), 'en lobby 不应保留 unhost_help_link');
  assert.deepStrictEqual(collectKeys(ZH, ''), collectKeys(EN, ''), 'zh/en repos 键集合应一致');
});

check('项目设置解除托管复用 /repos/remove，带 repo_key/provider 做同名仓隔离', function () {
  assert.ok(
    /G\.API\.post\('\/repos\/remove',\s*\{[^}]*full_name:\s*fullName,[^}]*repo_key:\s*_repoKey\(\),[^}]*provider:\s*_repoProvider\(\)/.test(
      SETTINGS
    ),
    'unhost 应以 full_name + repo_key + provider 调用 /repos/remove'
  );
});

check('项目设置解除托管走 showConfirm 且不要求输入仓库名', function () {
  const m = SETTINGS.match(/function unhost\(\)\s*\{[\s\S]*?\n\}/);
  const body = m ? m[0] : '';
  assert.ok(body, '项目设置应保留 unhost 函数');
  assert.ok(/G\.app\.showConfirm\(/.test(body), 'unhost 应走 showConfirm（取消/确认，不要求输入）');
  assert.ok(/t\('settings\.host\.confirm_remove'/.test(body), '确认文案应取 settings.host.confirm_remove');
  assert.ok(!/G\.app\.showPrompt\(/.test(body), 'unhost 不应再走 showPrompt 输入确认（与 dev 口径一致）');
  assert.ok(!/validate:|placeholder:/.test(body), '不要求输入仓库名，因此无校验与输入占位');
  assert.ok(/\{ danger: true \}/.test(body), '不可恢复动作应保留危险色强调');
});

check('确认文案复用区块警告的范围清单（单源，不各存一份）', function () {
  const zhMsg = ZH_SETTINGS.host.confirm_remove || '';
  const enMsg = EN_SETTINGS.host.confirm_remove || '';
  assert.ok(zhMsg.includes('{{name}}'), 'confirm_remove[zh] 应带仓库名占位');
  assert.ok(zhMsg.includes('{{scope}}') && zhMsg.includes('谨慎操作'),
    'confirm_remove[zh] 应引用 {{scope}} 并保留谨慎操作提示');
  assert.ok(enMsg.includes('{{name}}') && enMsg.includes('{{scope}}'), 'confirm_remove[en] 同构');
  const m = SETTINGS.match(/function unhost\(\)\s*\{[\s\S]*?\n\}/);
  const body = m ? m[0] : '';
  assert.ok(/scope:\s*t\('settings\.host\.unhost_warning'\)/.test(body),
    '弹窗的 scope 必须取自 settings.host.unhost_warning（清理范围单源）');
  for (const k of ['unhost_prompt_title', 'unhost_prompt_message', 'unhost_prompt_placeholder', 'unhost_name_mismatch']) {
    assert.ok(!(k in (ZH_SETTINGS.host || {})), `确认弹窗回退后不应残留输入式词条：${k}`);
  }
});

check('showPrompt 的全部插值都经 _esc（XSS 加固不回退）', function () {
  const m = APP_JS.match(/function showPrompt\(opts\)\s*\{[\s\S]*?\n  \}/);
  const body = m ? m[0] : '';
  assert.ok(body, 'app.js 应保留 showPrompt');
  for (const field of ['o.title', 'o.placeholder', 'o.value', 'o.cancelText', 'o.confirmText']) {
    const escaped = new RegExp('_esc\\([^)]*' + field.replace('.', '\\.'));
    assert.ok(escaped.test(body), `${field} 必须经 _esc 再进 innerHTML`);
  }
  assert.ok(!/o\.message/.test(body), 'showPrompt 不应重新引入未使用的 message 选项');
});

check('设置页警告覆盖完整影响范围（与 FAQ 指向一致）', function () {
  const zhWarn = ZH_SETTINGS.host.unhost_warning || '';
  const enWarn = EN_SETTINGS.host.unhost_warning || '';
  for (const m of ['Webhook', '凭据', '需求中心', '知识基线']) {
    assert.ok(zhWarn.includes(m), `unhost_warning[zh] 应覆盖 ${m}`);
  }
  for (const m of ['webhook', 'credentials', 'Issues Center', 'knowledge baseline']) {
    assert.ok(enWarn.includes(m), `unhost_warning[en] 应覆盖 ${m}`);
  }
});

check('FAQ 与 help.html 仅保留项目设置入口', function () {
  const q14 = q14Section(FAQ);
  assert.ok(/Q14[\s\S]{0,40}unhost/.test(q14), 'FAQ 应有取消托管小节（锚点 q14-unhost）');
  assert.ok(/GitHub/.test(q14) && /GitCode/.test(q14), 'FAQ 应覆盖 GitHub 与 GitCode');
  assert.ok(/项目设置[\s\S]{0,20}解除托管/.test(q14), 'FAQ 应说明项目设置入口');
  assert.ok(!/完整仓库名/.test(q14), 'FAQ 不应再要求输入完整仓库名（回退 dev 口径）');
  assert.ok(!/仓库列表卡片/.test(q14), 'FAQ 不应再声明仓库列表卡片入口');
  assert.ok(/不可恢复/.test(q14), 'FAQ 应说明不可恢复影响');
  assert.ok(/faq-q14-unhost/.test(HELP_HTML), 'help.html 生成物应包含该小节锚点');
  assert.ok(/取消（解除）托管/.test(HELP_HTML), 'help.html 生成物应包含取消托管步骤正文');
  assert.ok(!/完整仓库名/.test(HELP_HTML), 'help.html 生成物不应再要求输入完整仓库名');
});

check('FAQ 指引与弹窗实现同口径（不指向被弹窗遮住的区块）', function () {
  const m = FAQ.match(/2\. 在确认弹窗中核对[^\n]*/);
  assert.ok(m, 'FAQ 步骤 2 应要求「在确认弹窗中核对」');
  const line = m[0];
  assert.ok(line.includes('移除 Webhook') && line.includes('仓库级凭据'),
    'FAQ 步骤 2 应说明弹窗里能看到 Webhook/凭据影响');
  assert.ok(!line.includes('操作前先核对'),
    'FAQ 不应再让人去读「解除托管」区块的警告文案（该区块会被弹窗遮住）');
});

check('顶部清单与 check() 数量一致', function () {
  const bullets = (SELF.match(/^ \* +\d+\. /gm) || []).length; // 两位数序号只有一个空格
  const checks = (SELF.match(/^check\('/gm) || []).length;
  assert.strictEqual(bullets, checks, '顶部清单条数必须等于 check() 个数');
});

console.log('\nIssue #6768 unhost entry 源码断言全部通过 (' + passed + ' checks)');