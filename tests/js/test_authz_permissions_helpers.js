/*
 * 权限页 helpers/useKeyAdmin：分组纯函数与批量接口接线断言。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

(async () => {
  const mod = await import(
    pathToFileURL(
      path.resolve(__dirname, '../../src/api/frontend/app/src/views/permissions/helpers.js'),
    ).href
  );
  let passed = 0;
  function check(name, fn) {
    fn();
    passed++;
    console.log('  ✓ ' + name);
  }

  check('能力按分类分组并保留条目', () => {
    const groups = mod.groupedCaps(
      [
        { code: 'repo.code.read', category: '代码' },
        { code: 'repo.code.push', category: '代码' },
        { code: 'org.member.read', category: '成员' },
      ],
      (c) => c,
      '其他',
    );
    assert.deepStrictEqual(groups.map((g) => g.name), ['代码', '成员']);
    assert.strictEqual(groups[0].items.length, 2);
  });

  check('scope 生成与解析一致', () => {
    assert.strictEqual(mod.scopeOfOrg('org', '', 'acme'), 'org:acme');
    assert.strictEqual(mod.scopeOfOrg('repo', 'web', 'acme'), 'org:acme/repo:web');
    assert.strictEqual(mod.scopeOfOrg('repo', '', 'acme'), '');
    assert.strictEqual(mod.scopeRepo('org:acme/repo:web'), 'web');
  });

  check('成员附加授权只取非系统绑定', () => {
    const bindings = [
      { subject_ref: 'grape:1', bundle_code: 'org-owner', scope_ref: 'org:acme', status: 'active' },
      { subject_ref: 'grape:1', bundle_code: 'custom-a', scope_ref: 'org:acme', status: 'active' },
    ];
    const rows = mod.memberAdditionalGrants({ user_id: '1', role: 'owner' }, bindings);
    assert.strictEqual(rows.length, 1);
    assert.strictEqual(rows[0].bundle_code, 'custom-a');
  });

  check('key admin 走批量接口且不再吞异常回退空结果', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../../src/api/frontend/app/src/views/permissions/useKeyAdmin.js'),
      'utf8',
    );
    assert.ok(src.includes("'/authz/key-bindings'"));
    assert.ok(src.includes('/authz/role-capabilities-batch'));
    assert.ok(!src.includes('empty caps fallback'));
    assert.ok(!src.includes('empty capabilities fallback'));
  });

  const appDir = path.resolve(__dirname, '../../src/api/frontend/app');
  const vue = await import(pathToFileURL(path.join(appDir, 'node_modules/vue/dist/vue.runtime.esm-bundler.js')).href);
  const { useKeyAdmin } = await import(
    pathToFileURL(path.join(appDir, 'src/views/permissions/useKeyAdmin.js')).href
  );
  await check('key admin 失败不覆盖已有 keyScopes（行为级）', async () => {
    let fail = false;
    let toast = 0;
    const api = {
      get: async (url) => {
        if (url.includes('/authz/key-bindings')) {
          if (fail) throw new Error('boom');
          return { items: [{ subject_ref: 'key:7', bundle_code: 'repo-viewer', scope_ref: 'org:acme', status: 'active' }] };
        }
        return { items: [] };
      },
    };
    const call = async (method, url) => {
      try {
        return await api.get(url);
      } catch (e) {
        toast += 1;
        throw e;
      }
    };
    const orgId = vue.ref('acme');
    const tokens = vue.ref([]);
    const caps = vue.ref([]);
    const admin = useKeyAdmin({
      API: api,
      orgId,
      tokens,
      caps,
      call,
      t: (k) => k,
      G: { app: { showToast: () => { toast += 1; } } },
      orgNameOf: (x) => x,
      scopeLabel: (x) => x,
      setTab: () => {},
    });
    await admin.loadKeyScopes([{ id: '7' }]);
    assert.deepStrictEqual(admin.keyScopes.value['7'], ['org:acme']);
    fail = true;
    await assert.rejects(() => admin.loadKeyScopes([{ id: '7' }]), /boom/);
    assert.deepStrictEqual(admin.keyScopes.value['7'], ['org:acme']);
    assert.ok(toast >= 1);
  });

  console.log(`\n${passed} passed`);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
