/*
 * Issue #6004 — 新建项目弹窗平台集合改为「已绑定 ∪ PAT 凭据可用」并集（与仓库列表解耦）
 *
 * 背景：平台集合原由仓库列表 repo_key 前缀去重生成，且选择区仅 platforms.length > 1
 *   渲染 → 已绑定但 0 仓库的平台选不到、无法建首仓（死锁闭环）。
 *
 * 覆盖：
 *   1. createPlatformChoices 纯函数：去重 / 固定优先级排序 / 取名 / 单平台可产出
 *   2. 弹窗平台集合来源 = /auth/platform-links.providers（不再由仓库前缀派生）
 *   3. 选择区移除 platforms.length > 1 门槛，改为 createPlatforms.length（单平台也渲染）
 *   4. 无可选平台空态 + 原因 + 去绑定/更新凭据动作；提交前空平台守卫
 *   5. 仓库列表顶部筛选栏保留原口径（Out of Scope）
 *   6. zh/en 语言包 key 对齐
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEW = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/views/ReposView.vue'), 'utf8');
const LIB = fs.readFileSync(path.join(ROOT, 'src/api/frontend/app/src/lib/repo-provider.js'), 'utf8');
const ZH = JSON.parse(fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/zh/repos.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(path.join(ROOT, 'src/api/frontend/shell/locales/en/repos.json'), 'utf8'));

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log('  ✓ ' + name);
}

async function loadLib() {
  const code = LIB.replace(/^export\s+/gm, '');
  const url =
    'data:text/javascript;base64,' +
    Buffer.from(code + '\nexport { createPlatformChoices, platformChoices };\n').toString('base64');
  return import(url);
}

const label = (k) => ({ gitcode: 'GitCode', github: 'GitHub', gitee: 'Gitee', gitlab: 'GitLab' }[k] || k);
const ORDER = ['gitcode', 'github', 'gitee', 'gitlab'];

(async () => {
  const { createPlatformChoices, platformChoices } = await loadLib();

  check('纯函数：去重 + 固定优先级排序 + 取名', function () {
    assert.deepStrictEqual(createPlatformChoices(['github', 'gitcode', 'github'], label, ORDER), [
      { key: 'gitcode', name: 'GitCode' },
      { key: 'github', name: 'GitHub' },
    ]);
  });

  check('纯函数：单平台（绑定但 0 仓库）也能产出可选项', function () {
    assert.deepStrictEqual(createPlatformChoices(['github'], label, ORDER), [
      { key: 'github', name: 'GitHub' },
    ]);
  });

  check('纯函数：空集合返回空列表（走空态分支）', function () {
    assert.deepStrictEqual(createPlatformChoices([], label, ORDER), []);
    assert.deepStrictEqual(createPlatformChoices(null, label, ORDER), []);
  });

  check('纯函数：platformChoices 复用去重/取名，可选 order 不改变旧调用口径', function () {
    assert.deepStrictEqual(
      platformChoices(['github', 'gitcode', 'github'], [], label, ORDER),
      createPlatformChoices(['github', 'gitcode', 'github'], label, ORDER),
      'createPlatformChoices 应与 platformChoices(order) 结果一致'
    );
    assert.deepStrictEqual(
      platformChoices(['gitee', 'gitcode'], [{ repo_key: 'github:a/b' }], label).map((p) => p.key),
      ['gitee', 'gitcode', 'github'],
      'order 缺省时应保持来源顺序（不改旧行为）'
    );
  });

  check('弹窗平台集合来源 = /auth/platform-links.providers（与仓库列表解耦）', function () {
    assert.ok(/\/auth\/platform-links/.test(VIEW), '应调用 /auth/platform-links');
    assert.ok(/const createPlatforms = computed/.test(VIEW), '应有 createPlatforms computed');
    assert.ok(/linkProviders\.value\.slice\(\)/.test(VIEW), '正常路径以平台关系接口 providers 为来源');
    assert.ok(
      /createPlatformChoices\(keys/.test(VIEW),
      '集合由 createPlatformChoices 统一去重/排序（不经仓库前缀）'
    );
    assert.ok(!/createPlatformChoices\(platforms\.value/.test(VIEW), '正常路径不得由仓库前缀派生集合');
  });

  check('选择区移除 platforms.length > 1 门槛，改用 createPlatforms.length', function () {
    const modal = VIEW.slice(VIEW.indexOf('id="createRepoModal"'), VIEW.indexOf('create-repo-actions'));
    assert.ok(/v-if="createPlatforms\.length"/.test(modal), '选择区应存在可用平台即渲染');
    assert.ok(/v-for="p in createPlatforms"/.test(modal), '平台按钮应遍历 createPlatforms');
    assert.ok(!/v-if="platforms\.length > 1"/.test(modal), '弹窗不应再用 platforms.length > 1');
    assert.ok(/cr-platform-act/.test(modal), '单平台仍需标识当前选中');
  });

  check('仓库列表筛选栏保留原口径（Out of Scope）', function () {
    const i = VIEW.indexOf('rv-platform-bar');
    assert.ok(i >= 0, '筛选栏应存在');
    assert.ok(/v-if="platforms\.length > 1"/.test(VIEW.slice(i - 80, i + 160)), '筛选栏仍按有仓库平台过滤');
  });

  check('无可选平台空态：原因 + 去绑定/更新凭据动作 + 加载态', function () {
    const modal = VIEW.slice(VIEW.indexOf('id="createRepoModal"'), VIEW.indexOf('create-repo-actions'));
    assert.ok(/repos\.create\.no_platform_unbound/.test(VIEW), '应有「未绑定/不支持建仓」原因');
    assert.ok(/repos\.create\.no_platform_cred/.test(VIEW), '应有「凭据失效」原因');
    assert.ok(/repos\.create\.platform_loading/.test(modal), '应有加载态文案');
    assert.ok(/@click="goFixCredential"/.test(modal), '空态应提供去绑定/更新凭据动作');
  });

  check('默认平台取 createPlatforms 首位；无平台时禁用提交并守卫', function () {
    assert.ok(/createModal\.provider = createPlatforms\.value\.length > 0/.test(VIEW), 'openCreateModal 用 createPlatforms');
    assert.ok(/createModal\.submitting \|\| !createPlatforms\.length/.test(VIEW), '无可用平台应禁用提交');
    assert.ok(/repos\.create\.err_no_platform/.test(VIEW), 'submitCreate 应有空平台守卫');
  });

  check('接口失败回退本地绑定 ∪ 仓库前缀（避免整块消失）', function () {
    assert.ok(/linkLoadFailed\.value/.test(VIEW), '应有接口失败标记');
    assert.ok(/localUserBindings\(\)/.test(VIEW), '失败回退应含本地身份绑定');
    assert.ok(/platforms\.value\.forEach/.test(VIEW), '失败回退应含仓库前缀兜底');
  });

  check('接口失败：清空陈旧凭据状态 + 失败原因 + 显式重试', function () {
    const catchBlock = VIEW.slice(VIEW.indexOf('.catch(() => {', VIEW.indexOf('function loadPlatformLinks')));
    assert.ok(/linkNeedsReauth\.value = \[\]/.test(catchBlock), '失败时应清空陈旧 needs_reauth');
    assert.ok(/linkCredentialBroken\.value = \[\]/.test(catchBlock), '失败时应清空陈旧 credential_broken');
    assert.ok(/repos\.create\.no_platform_failed/.test(VIEW), '失败空态应给出读取失败原因');
    const modal = VIEW.slice(VIEW.indexOf('id="createRepoModal"'), VIEW.indexOf('create-repo-actions'));
    assert.ok(/v-if="linkLoadFailed"/.test(modal), '失败空态应提供重试按钮');
    assert.ok(/@click="loadPlatformLinks"/.test(modal), '重试按钮应重新拉取平台关系');
  });

  check('zh/en 语言包 key 对齐', function () {
    ['platform_loading', 'no_platform_unbound', 'no_platform_cred', 'no_platform_failed', 'go_bind', 'retry', 'err_no_platform'].forEach(
      function (k) {
        assert.ok(ZH.create && ZH.create[k], 'zh 缺词条 ' + k);
        assert.ok(EN.create && EN.create[k], 'en 缺词条 ' + k);
      }
    );
  });

  console.log('\n' + passed + ' 组断言全部通过 (test_issue_6004_create_platform_set)');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});