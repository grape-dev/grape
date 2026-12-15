/*
 * Issue #6768 — 移除「我的项目」列表页「解除托管」入口，能力收敛到项目设置页并加二次确认
 *
 * 运行：node tests/js/test_issue_6768_unhost_entry.js
 *
 * 锁住的行为（清单与 check() 一一对应，增删断言时同步本清单）：
 *   1. #repos 列表页不再渲染「解除托管」按钮与帮助入口，也不再接线解除托管；
 *   2. zh/en repos.json 不再保留 unhost_btn / unhost_help_link，且键集合一致；
 *   3. 项目设置页解除托管仍复用 /repos/remove，并带 repo_key/provider 做同名仓跨平台隔离；
 *   4. 项目设置页改为输入完整仓库名（repo.fullName）的二次确认，不符时无法确认；
 *   5. 确认弹窗先讲清后果：必须传 message 影响说明（清空范围 + 不可恢复 + 谨慎操作），
 *      且 showPrompt 渲染前经 _esc 转义；
 *   6. zh/en 的 unhost_warning 覆盖完整影响范围（与 FAQ 指向一致）；
 *   7. FAQ 源文件与生成的 help.html 均只声明「项目设置」入口；
 *   8. 本清单条数与 check() 个数一致（CS2-05 防复发）。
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

check('项目设置解除托管改为输入完整仓库名的二次确认', function () {
  const m = SETTINGS.match(/function unhost\(\)\s*\{[\s\S]*?\n\}/);
  const body = m ? m[0] : '';
  assert.ok(body, '项目设置应保留 unhost 函数');
  assert.ok(/G\.app\.showPrompt\(\{/.test(body), 'unhost 应使用 showPrompt 做输入确认');
  assert.ok(/const fullName = repo\.value\.fullName/.test(body), '确认对象应为完整仓库名');
  assert.ok(
    /validate:\s*function\s*\(val\)\s*\{[\s\S]{0,160}val !== fullName[\s\S]{0,120}return false/.test(
      body
    ),
    '输入与仓库名不一致时应拒绝确认'
  );
  assert.ok(!/G\.app\.showConfirm\(/.test(body), 'unhost 不应再走无输入的 showConfirm');
  // D1（#3777 首轮）：警示级别不是 showToast 的合法位置，第二参会被当成描述文本渲染
  assert.ok(
    !/showToast\(t\('settings\.host\.unhost_name_mismatch'[^)]*\)\s*,/.test(body),
    '不匹配提示不应给 showToast 传第二参（会被渲染成描述行）'
  );
  assert.ok(/danger:\s*true/.test(body), '不可恢复动作应保留危险色强调（showPrompt danger）');
});

check('解除托管确认弹窗必须先讲清后果（影响说明 + 输入名）', function () {
  const m = SETTINGS.match(/function unhost\(\)\s*\{[\s\S]*?\n\}/);
  const body = m ? m[0] : '';
  assert.ok(
    /message:\s*t\('settings\.host\.unhost_prompt_message'/.test(body),
    '确认弹窗必须带影响说明（message），不能只有一个输入框'
  );
  const zhMsg = ZH_SETTINGS.host.unhost_prompt_message || '';
  const enMsg = EN_SETTINGS.host.unhost_prompt_message || '';
  for (const m2 of ['需求中心', '流水线', '项目知识基线', '不可恢复', '谨慎操作']) {
    assert.ok(zhMsg.includes(m2), `unhost_prompt_message[zh] 应包含 ${m2}`);
  }
  for (const m2 of ['Issues Center', 'pipeline', 'knowledge baseline', 'cannot be undone']) {
    assert.ok(enMsg.includes(m2), `unhost_prompt_message[en] 应包含 ${m2}`);
  }
  assert.ok(/prompt-message/.test(APP_JS), 'showPrompt 应渲染 message 区块');
  assert.ok(/message[\s\S]{0,120}_esc\(o\.message\)/.test(APP_JS), 'message 必须经 _esc 转义');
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
  assert.ok(/完整仓库名/.test(q14), 'FAQ 应说明输入完整仓库名的二次确认');
  assert.ok(!/仓库列表卡片/.test(q14), 'FAQ 不应再声明仓库列表卡片入口');
  assert.ok(/不可恢复/.test(q14), 'FAQ 应说明不可恢复影响');
  assert.ok(/faq-q14-unhost/.test(HELP_HTML), 'help.html 生成物应包含该小节锚点');
  assert.ok(/取消（解除）托管/.test(HELP_HTML), 'help.html 生成物应包含取消托管步骤正文');
  assert.ok(/完整仓库名/.test(HELP_HTML), 'help.html 生成物应包含输入完整仓库名的确认说明');
});

check('顶部清单与 check() 数量一致（CS2-05 防复发）', function () {
  const bullets = (SELF.match(/^ \* {3}\d+\. /gm) || []).length;
  const checks = (SELF.match(/^check\('/gm) || []).length;
  assert.strictEqual(bullets, checks, '顶部清单条数必须等于 check() 个数');
});

console.log('\nIssue #6768 unhost entry 源码断言全部通过 (' + passed + ' checks)');