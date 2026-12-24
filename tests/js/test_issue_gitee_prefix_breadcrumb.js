const assert = require('assert');
const path = require('path');
const fs = require('fs');

const root = path.resolve(__dirname, '../..');
const LIB = path.join(root, 'src/api/frontend/app/src/lib/repo-key.js');
const APP = path.join(root, 'src/api/frontend/shell/js/app.js');
const VIEWS_DIR = path.join(root, 'src/api/frontend/app/src/views');

async function loadLib() {
  const code = fs.readFileSync(LIB, 'utf8').replace(/^export\s+/gm, '');
  const url = 'data:text/javascript;base64,' +
    Buffer.from(code + '\nexport { stripRepoPrefix };\n').toString('base64');
  return import(url);
}

function extractFn(src, name) {
  const start = src.indexOf('function ' + name + '(');
  assert.ok(start >= 0, '找不到函数 ' + name);
  let i = src.indexOf('{', start);
  let depth = 0;
  for (let j = i; j < src.length; j++) {
    if (src[j] === '{') depth++;
    else if (src[j] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, j + 1);
    }
  }
  throw new Error('函数未闭合: ' + name);
}

(async () => {
  const { stripRepoPrefix } = await loadLib();

  assert.strictEqual(stripRepoPrefix('gitee:acme-team/demo'), 'acme-team/demo');
  assert.strictEqual(stripRepoPrefix('gitlab:grp/sub/proj'), 'grp/sub/proj');
  assert.strictEqual(stripRepoPrefix('gitcode:a/b'), 'a/b');
  assert.strictEqual(stripRepoPrefix('github:a/b'), 'a/b');
  assert.strictEqual(stripRepoPrefix('codearts:o/r'), 'o/r');

  assert.strictEqual(stripRepoPrefix('a/b'), 'a/b');
  assert.strictEqual(stripRepoPrefix('weird:name'), 'weird:name');
  assert.strictEqual(stripRepoPrefix('http://x/y'), 'http://x/y');
  assert.strictEqual(stripRepoPrefix(':owner/repo'), ':owner/repo');
  assert.strictEqual(stripRepoPrefix(''), '');
  assert.strictEqual(stripRepoPrefix(null), '');

  const prev = globalThis.stripRepoPrefix;
  globalThis.stripRepoPrefix = () => 'delegated/called';
  try {
    const lib2 = await loadLib();
    assert.strictEqual(lib2.stripRepoPrefix('gitee:a/b'), 'delegated/called');
  } finally {
    if (prev === undefined) delete globalThis.stripRepoPrefix;
    else globalThis.stripRepoPrefix = prev;
  }

  const offenders = [];
  for (const f of fs.readdirSync(VIEWS_DIR)) {
    if (!/\.(vue|js)$/.test(f)) continue;
    const src = fs.readFileSync(path.join(VIEWS_DIR, f), 'utf8');
    for (const m of src.matchAll(/replace\(\s*\/\^\((?:gitcode\|github|github\|gitcode)\):/g)) {
      offenders.push(f + ' -> ' + m[0]);
    }
  }
  assert.deepStrictEqual(offenders, [], '仍有写死的平台前缀剥离: ' + offenders.join(', '));

  const appSrc = fs.readFileSync(APP, 'utf8');
  const sessionStore = {};
  const fakeSession = {
    getItem: (k) => (k in sessionStore ? sessionStore[k] : null),
    setItem: (k, v) => { sessionStore[k] = String(v); },
    removeItem: (k) => { delete sessionStore[k]; },
  };
  sessionStore.currentRepo = JSON.stringify({
    fullName: 'gitee:acme-team/demo',
    owner: 'gitee:acme-team',
    name: 'demo',
    repoKey: 'gitee:acme-team/demo',
  });
  const shellStrip = new Function(
    extractFn(appSrc, 'stripRepoPrefix') + '\nreturn stripRepoPrefix;'
  )();
  const currentRepo = new Function(
    'stripRepoPrefix', 'sessionStorage',
    extractFn(appSrc, 'currentRepo') + '\nreturn currentRepo;'
  )(shellStrip, fakeSession);
  const r = currentRepo();
  assert.strictEqual(r.fullName, 'acme-team/demo', 'fullName 未剥净');
  assert.strictEqual(r.owner, 'acme-team', 'owner 未剥净');
  assert.strictEqual(r.name, 'demo', 'name 被改坏');
  assert.strictEqual(r.repoKey, 'gitee:acme-team/demo', 'repoKey 必须保留前缀');
  const again = JSON.parse(sessionStore.currentRepo);
  assert.strictEqual(again.fullName, 'acme-team/demo', '剥净结果未回写 sessionStorage');

  sessionStore.currentRepo = JSON.stringify({
    fullName: 'gitlab:grp/sub/proj', owner: 'gitlab:grp', name: 'sub',
    repoKey: 'gitlab:grp/sub/proj',
  });
  const gl = currentRepo();
  assert.strictEqual(gl.fullName, 'grp/sub/proj');
  assert.strictEqual(gl.owner, 'grp/sub');
  assert.strictEqual(gl.name, 'proj');

  sessionStore.currentRepo = JSON.stringify({
    fullName: 'owner/repo', owner: 'owner', name: 'repo', repoKey: 'gitcode:owner/repo',
  });
  const clean = currentRepo();
  assert.strictEqual(clean.fullName, 'owner/repo');
  assert.strictEqual(clean.owner, 'owner');
  assert.strictEqual(clean.name, 'repo');

  console.log('PASS tests/js/test_issue_gitee_prefix_breadcrumb.js');
})().catch((e) => {
  console.error('FAIL', e && e.message);
  process.exit(1);
});