const assert = require('assert');
const path = require('path');
const fs = require('fs');

const root = path.resolve(__dirname, '../..');
const LIB = path.join(root, 'src/api/frontend/app/src/lib/repo-provider.js');
const APP = path.join(root, 'src/api/frontend/shell/js/app.js');

async function loadLib() {
  const code = fs.readFileSync(LIB, 'utf8').replace(/^export\s+/gm, '');
  const url = 'data:text/javascript;base64,' + Buffer.from(code + '\nexport { providerFromRepoKey, repoKeyOf, platformChoices };\n').toString('base64');
  return import(url);
}

(async () => {
  const { providerFromRepoKey, repoKeyOf, platformChoices } = await loadLib();

  assert.strictEqual(providerFromRepoKey('gitee:demo-owner/demo'), 'gitee');
  assert.strictEqual(providerFromRepoKey('gitcode:a/b'), 'gitcode');
  assert.strictEqual(providerFromRepoKey('github:a/b'), 'github');
  assert.strictEqual(providerFromRepoKey('gitlab:f/g/r'), 'gitlab');
  assert.strictEqual(providerFromRepoKey('codearts:x/y'), 'codearts');

  assert.strictEqual(providerFromRepoKey('owner/repo'), '');
  assert.strictEqual(providerFromRepoKey(''), '');
  assert.strictEqual(providerFromRepoKey(null), '');

  assert.strictEqual(providerFromRepoKey('http://x/y'), '');
  assert.strictEqual(providerFromRepoKey(':owner/repo'), '');
  assert.strictEqual(providerFromRepoKey('Owner:repo/x'), '');

  const src = fs.readFileSync(APP, 'utf8');
  const snippet = src.slice(src.indexOf('function stripRepoPrefix'), src.indexOf('window.stripRepoPrefix'));
  const stripRepoPrefix = new Function(snippet + '\nreturn stripRepoPrefix;')();
  assert.strictEqual(stripRepoPrefix('gitee:a/b'), 'a/b');
  assert.strictEqual(stripRepoPrefix('gitcode:a/b'), 'a/b');
  assert.strictEqual(stripRepoPrefix('gitlab:x/y/z'), 'x/y/z');
  assert.strictEqual(stripRepoPrefix('a/b'), 'a/b');
  assert.strictEqual(stripRepoPrefix('weird:name'), 'weird:name');
  assert.strictEqual(stripRepoPrefix(''), '');

  assert.ok(!/gitcodeRepos|githubRepos/.test(src), '侧边栏仍存在二分分组变量');
  assert.ok(/__REPO_PLATFORMS__/.test(src) || /groups\[p\]/.test(src), '侧边栏未按前缀分组');

  assert.strictEqual(repoKeyOf({ provider: 'gitee', full_name: 'o/r' }), 'gitee:o/r');
  assert.strictEqual(repoKeyOf({ provider: 'github', full_name: 'o/r' }), 'github:o/r');
  assert.strictEqual(repoKeyOf({ repo_key: 'gitlab:x/y', provider: 'github' }), 'gitlab:x/y');
  assert.strictEqual(repoKeyOf({ full_name: 'o/r' }), '', '无 provider 线索时不得默认 gitcode');
  assert.strictEqual(repoKeyOf({ repoKey: 'gitee:o/r', fullName: 'o/r' }), 'gitee:o/r');
  assert.strictEqual(repoKeyOf({ provider: 'gitlab', fullName: 'g/r' }), 'gitlab:g/r');
  assert.strictEqual(repoKeyOf({ fullName: 'o/r' }), 'gitcode:o/r',
    '旧会话（仅 fullName，早于多平台）应恢复 gitcode 兜底而不是空键');

  const label = (k) => ({ gitcode: 'GitCode', github: 'GitHub', gitee: 'Gitee', gitlab: 'GitLab' }[k] || k);
  assert.deepStrictEqual(
    platformChoices(['gitee', 'gitcode'], [{ repo_key: 'github:a/b' }, { repo_key: 'gitee:c/d' }], label),
    [{ key: 'gitee', name: 'Gitee' }, { key: 'gitcode', name: 'GitCode' }, { key: 'github', name: 'GitHub' }]
  );
  assert.deepStrictEqual(platformChoices(['gitee'], [], label), [{ key: 'gitee', name: 'Gitee' }]);

  console.log('test_repo_provider: 7 groups passed');
})();