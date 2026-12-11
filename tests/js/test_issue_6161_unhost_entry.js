/*
 * Issue #6161 — 已托管项目补齐「解除托管」入口、影响说明与帮助文档（源码级断言）
 *
 * 运行：node tests/js/test_issue_6161_unhost_entry.js
 *
 * 锁 5 件事：
 *   1. 仓库列表已托管卡片渲染「解除托管」按钮（danger 样式、@click.stop 接线 unhostRepo）；
 *   2. 解除托管复用 /repos/remove，且带 repo_key/provider 做同名仓跨平台隔离；
 *   3. 确认文案说明解除 webhook/授权 + 数据清理且不可恢复，zh/en 键集合一致；
 *   4. #repos 提供可跳转的帮助说明入口，指向 FAQ 取消托管步骤；
 *   5. FAQ 源文件与生成的 help.html 均包含 GitHub/GitCode 取消托管步骤与入口说明。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'),
  'utf8'
);
const SETTINGS = fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/app/src/views/SettingsView.vue'),
  'utf8'
);
const ZH = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8')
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

check('已托管卡片渲染「解除托管」按钮（danger 样式 + unhostRepo 接线）', function () {
  assert.ok(
    /<button\s+v-if="r\.is_hosted"\s+class="project-card-btn project-card-btn-danger"[\s\S]{0,260}@click\.stop="unhostRepo\(r, \$event\)"[\s\S]{0,80}t\('repos\.managed\.unhost_btn'\)/.test(
      VIEW
    ),
    '已托管卡片应有 danger「解除托管」按钮并接线 unhostRepo(r, $event)'
  );
  assert.ok(/unhostingRepo === repoIdentity\(r\)/.test(VIEW),
    '解除托管按钮应在在途请求期间禁用（unhostingRepo 守卫）');
});

check('解除托管复用 /repos/remove，带 repo_key/provider 做同名仓隔离', function () {
  assert.ok(/G\.API\.post\('\/repos\/remove',\s*\{[\s\S]{0,120}full_name: fullName,[\s\S]{0,120}repo_key: _rk,[\s\S]{0,120}provider: providerFromRepoKey\(_rk\)/.test(VIEW),
    'unhostRepo 应以 full_name + repo_key + provider 调用 /repos/remove');
});

check('确认文案说明解除 webhook/授权 + 数据清理不可恢复', function () {
  const zh = ZH.unhost.confirm;
  const en = EN.unhost.confirm;
  assert.ok(/Webhook|授权/.test(zh), 'zh 确认文案应提及解除 webhook/授权');
  assert.ok(/不可恢复/.test(zh), 'zh 确认文案应标注不可恢复');
  assert.ok(/任务|流水线/.test(zh), 'zh 确认文案应说明任务/流水线数据清理');
  assert.ok(/webhook|authorization/i.test(en), 'en 确认文案应提及 webhook/authorization');
  assert.ok(/cannot be undone|not be recovered/i.test(en), 'en 确认文案应标注不可恢复');
  assert.ok(/tasks|pipeline/i.test(en), 'en 确认文案应说明任务/流水线数据清理');
});

check('zh/en unhost 文案块键集合一致', function () {
  assert.deepStrictEqual(
    Object.keys(ZH.unhost).sort(),
    Object.keys(EN.unhost).sort(),
    'zh/en unhost 键应一一对应'
  );
});

check('#repos 提供可跳转的取消托管帮助入口', function () {
  assert.ok(/unhostHelpUrl/.test(VIEW) && /\/static\/help\.html#\/usage\/faq#faq-q14-unhost/.test(VIEW),
    '应有指向 FAQ 取消托管步骤的帮助链接常量');
  assert.ok(/t\('repos\.lobby\.unhost_help_link'\)/.test(VIEW), '帮助入口应有 i18n 文案');
  assert.ok(
    typeof ZH.lobby.unhost_help_link === 'string' && ZH.lobby.unhost_help_link.length > 0,
    'zh lobby 应有 unhost_help_link 词条'
  );
  assert.ok(
    typeof EN.lobby.unhost_help_link === 'string' && EN.lobby.unhost_help_link.length > 0,
    'en lobby 应有 unhost_help_link 词条'
  );
  assert.ok(/:href="unhostHelpUrl"/.test(VIEW), '帮助入口应绑定 help.html 跳转地址');
});

check('FAQ 源文件与生成物均含 GitHub/GitCode 取消托管步骤', function () {
  assert.ok(/Q14[\s\S]{0,40}unhost/.test(FAQ), 'FAQ 应有取消托管小节（锚点 q14-unhost）');
  assert.ok(/GitHub/.test(FAQ) && /GitCode/.test(FAQ), 'FAQ 应覆盖 GitHub 与 GitCode');
  assert.ok(/项目设置[\s\S]{0,20}解除托管/.test(FAQ), 'FAQ 应说明项目设置入口');
  assert.ok(/不可恢复/.test(FAQ), 'FAQ 应说明不可恢复影响');
  assert.ok(/faq-q14-unhost/.test(HELP_HTML), 'help.html 生成物应包含该小节锚点');
  assert.ok(/取消（解除）托管/.test(HELP_HTML), 'help.html 生成物应包含取消托管步骤正文');
});

check('项目设置入口保留并与列表入口口径一致（均调用 /repos/remove）', function () {
  assert.ok(/function unhost\(\)/.test(SETTINGS), '项目设置应保留 unhost 函数');
  assert.ok(/G\.API\.post\('\/repos\/remove'/.test(SETTINGS), '项目设置入口应复用 /repos/remove');
});

console.log('\nIssue #6161 unhost entry 源码断言全部通过 (' + passed + '/7)');