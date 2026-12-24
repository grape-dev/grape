/*
 * 仓库宿主 provider 推导（FS-01，源码级断言）
 *
 * 迁移说明：原测试沙箱执行 legacy repos.js；Vue 迁移后为按 repo_key 前缀推导。
 *   1. github: 前缀 → github 品牌/域名；其它（gitcode:）→ gitcode
 *   2. 外部链接按前缀拼正确域名（github.com / gitcode.com）
 *   3. 平台筛选按前缀匹配，不靠字符串包含（避免 githubxx 误判）
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/ReposView.vue'), 'utf8');

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

check('前缀推导品牌图标与名称', function () {
  // 2026-11-14：全量前缀解析（原实现只认 github，其余全回落 gitcode —— gitee/gitlab 品牌错）
  assert.ok(/return i > 0 \? rk\.slice\(0, i\) : 'gitcode'/.test(VIEW), '应按前缀解析 provider');
  assert.ok(/platformIcon\(repoProvider\(r\), 14\)/.test(VIEW), '图标应按解析出的 provider 取');
  assert.ok(/platformLabel\(prov\)/.test(VIEW), '名称应走统一 platformLabel（含 gitee/gitlab）');
});

check('外链优先使用接口 web_url，未知平台不回落 gitcode', function () {
  assert.ok(/r && r\.web_url/.test(VIEW), '应优先使用接口返回的 web_url');
  assert.ok(/window\.platformRepoUrl\(prov, fn\)/.test(VIEW),
    '无 web_url 时应走统一 platformRepoUrl(provider, path)');
  const start = VIEW.indexOf('function repoUrl(');
  const body = VIEW.slice(start, VIEW.indexOf('\n}', start) + 2);
  assert.ok(!/gitcode\.com/.test(body), 'repoUrl 不应回落 gitcode.com');
  assert.ok(!/https:\/\//.test(body), 'repoUrl 不应硬编码 https://');
  const icons = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/shell/js/platform-icons.js'), 'utf8');
  assert.ok(/window\.platformRepoUrl = function/.test(icons),
    'platform-icons.js 应提供 platformRepoUrl');
});

check('筛选按前缀严格匹配（非 includes）', function () {
  // arch-weekly-11 d2787875 (D102-F)：筛选改成「被选平台前缀精确匹配 + 裸键归 gitcode」，
  // 原「非 github 即 gitcode」把 gitee 错归 gitcode 桶 —— 这里锁新口径。
  assert.ok(/return rk\.indexOf\(platformFilter\.value \+ ':'\) === 0/.test(VIEW), '筛选应按前缀精确匹配');
  assert.ok(/if \(!rk\) return platformFilter\.value === 'gitcode'/.test(VIEW), '裸键应归 gitcode');
  assert.ok(!/platformFilter[\s\S]{0,60}\.includes\(/.test(VIEW), '不应退化为 contains 匹配');
});

check('平台栏数据源 = 有仓库的平台 ∪ 身份绑定兜底', function () {
  // d2787875：PAT 不产生身份行，bindings 当权威会让纯 PAT 平台整条平台栏消失。
  assert.ok(/repos\.value\.forEach\(\(r\) => \{[\s\S]{0,160}repo_key/.test(VIEW), '平台应取自仓库 repo_key');
  assert.ok(/if \(!Object\.keys\(keys\)\.length\)[\s\S]{0,120}bindings\.forEach/.test(VIEW), '无仓库时回退 bindings');
  assert.ok(/rk\.indexOf\(':'\) > 0 \? rk\.split\(':'\)\[0\] : 'gitcode'/.test(VIEW), '裸键归 gitcode');
});

check('平台目录下发后自定义 GitLab 外链与方言路径正确', function () {
  const vm = require('vm');
  const icons = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/shell/js/platform-icons.js'), 'utf8');
  const sandbox = { window: {} };
  sandbox.window = sandbox;
  vm.runInNewContext(icons, sandbox);
  const w = sandbox.window;
  w.platformSetCatalog([
    { provider: 'gitlab-imom', host: '127.0.0.1:18080', scheme: 'http', dialect: 'gitlab' },
  ]);
  assert.strictEqual(w.platformHost('gitlab-imom'), '127.0.0.1:18080');
  assert.strictEqual(
    w.platformRepoUrl('gitlab-imom', 'imom/public/imom-code/test-grape'),
    'http://127.0.0.1:18080/imom/public/imom-code/test-grape'
  );
  assert.strictEqual(
    w.platformVcsUrl('gitlab-imom', 'imom/public/imom-code/test-grape', '/issues/5'),
    'http://127.0.0.1:18080/imom/public/imom-code/test-grape/-/issues/5'
  );
  assert.strictEqual(
    w.platformVcsUrl('gitlab-imom', 'imom/public/imom-code/test-grape', '/pull/7'),
    'http://127.0.0.1:18080/imom/public/imom-code/test-grape/-/merge_requests/7'
  );
  assert.strictEqual(
    w.platformVcsUrl('gitlab', 'grp/sub/proj', '/issues/5'),
    'https://gitlab.com/grp/sub/proj/-/issues/5'
  );
});

check('平台目录未给 scheme 时不凭空回落 https；Observability 不再硬编码 gitcode', function () {
  const vm = require('vm');
  const icons = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/shell/js/platform-icons.js'), 'utf8');
  const sandbox = { window: {} };
  sandbox.window = sandbox;
  vm.runInNewContext(icons, sandbox);
  const w = sandbox.window;
  w.platformSetCatalog([{ provider: 'custom-noscheme', host: 'git.example.com', dialect: 'gitlab' }]);
  assert.strictEqual(w.platformScheme('custom-noscheme'), '');
  assert.strictEqual(w.platformRepoUrl('custom-noscheme', 'o/r'), '');
  assert.strictEqual(w.platformScheme('gitlab'), 'https');
  const obs = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/app/src/views/ObservabilityView.vue'), 'utf8');
  assert.ok(!obs.includes("https://gitcode.com/'"), 'Observability 不应硬编码 gitcode 域名');
  assert.ok(/platformVcsUrl/.test(obs), 'Observability Issue 链接应走平台目录');
  assert.ok(!obs.includes("'/-/issues/'"), 'Observability 不再本地拼接 GitLab issue 路径');
});

check('_vcsUrl 走平台目录与方言路径，Dashboard 的 Issue 链接走 platformVcsUrl', function () {
  const appJs = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/shell/js/app.js'), 'utf8');
  const start = appJs.indexOf('function _vcsUrl(');
  const body = appJs.slice(start, appJs.indexOf('\n}', start) + 2);
  assert.ok(/platformVcsUrl/.test(body), '_vcsUrl 应消费 platformVcsUrl');
  assert.ok(/platformSetCatalog/.test(appJs), '应加载平台目录并注入前端');
  const dash = fs.readFileSync(
    path.resolve(__dirname, '../../src/api/frontend/app/src/views/DashboardView.vue'), 'utf8');
  const di = dash.indexOf('function pipeIssueUrl(');
  const dashBody = dash.slice(di, dash.indexOf('\n}', di) + 2);
  assert.ok(/platformVcsUrl/.test(dashBody),
    'Dashboard Issue 链接应消费 platformVcsUrl 单一真源');
  assert.ok(!dashBody.includes("'/-/issues/'"),
    'Dashboard 不再本地重复 GitLab 路径映射');
});

console.log('\nprovider 推导全部通过 (' + passed + '/7)');
