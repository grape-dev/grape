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

  check('key admin 使用 key-bindings 携带的能力且不需要跨组织批量查询', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../../src/api/frontend/app/src/views/permissions/useKeyAdmin.js'),
      'utf8',
    );
    assert.ok(src.includes("'/authz/key-bindings'"));
    assert.ok(!src.includes('/authz/role-capabilities-batch'));
    assert.ok(src.includes('bindingCaps'));
    assert.ok(src.includes('showKeyScope'));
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

  await (async () => {
    const bindings = [
      { subject_ref: 'key:1', status: 'active', bundle_id: 'b1', bundle_code: 'key-1', scope_ref: 'org:team-1',
        capabilities: [{ code: 'org.member.read', name_zh: '查看组织成员' }, { code: 'repo.code.read', name_zh: '读取代码' }] },
      { subject_ref: 'key:1', status: 'active', bundle_id: 'b2', bundle_code: 'key-1', scope_ref: 'org:personal-1',
        capabilities: [{ code: 'repo.issue.create', name_zh: '创建 Issue' }] },
    ];
    let batches = 0;
    const api = {
      get: async (url) => {
        if (url.includes('/authz/key-bindings')) return { items: bindings };
        if (url.includes('/authz/repos')) return { items: [] };
        if (url.includes('/authz/role-capabilities-batch')) { batches += 1; throw new Error('batch should not be called'); }
        return { items: [] };
      },
    };
    const call = async (method, url) => api.get(url);
    const orgId = vue.ref('team-1');
    const tokens = vue.ref([{ id: '1' }]);
    const caps = vue.ref([
      { code: 'org.member.read', domain: 'org' },
      { code: 'repo.code.read', domain: 'repo' },
      { code: 'repo.issue.create', domain: 'repo' },
    ]);
    const admin = useKeyAdmin({
      API: api, orgId, tokens, caps, call, t: (k) => k,
      G: { app: { showToast: () => {} } }, orgNameOf: (x) => x, scopeLabel: (x) => x, setTab: () => {},
    });
    await admin.toggleKey('1');
    assert.strictEqual(batches, 0);
    assert.strictEqual(admin.keyDetail.value.length, 2);
    assert.deepStrictEqual(admin.keyDetail.value.map((g) => g.caps.map((c) => c.code)), [
      ['org.member.read', 'repo.code.read'],
      ['repo.issue.create'],
    ]);
    await admin.showKeyScope('1', 'org:personal-1');
    assert.strictEqual(admin.keyDetailScope.value, 'org:personal-1');
    assert.strictEqual(admin.keyDetail.value.length, 1);
    assert.deepStrictEqual(admin.keyDetail.value[0].caps.map((c) => c.code), ['repo.issue.create']);
    await admin.showKeyScope('1', 'org:personal-1');
    assert.strictEqual(admin.keyDetailId.value, '');
    await admin.editKey('1');
    assert.strictEqual(admin.keyEditorOpen.value, true);
    assert.strictEqual(admin.keyRows.value.length, 2);
    assert.deepStrictEqual(admin.keyRows.value.map((r) => r.capabilities), [
      ['org.member.read', 'repo.code.read'],
      ['repo.issue.create'],
    ]);
    assert.deepStrictEqual(admin.keyRows.value.map((r) => r.org_id), ['team-1', 'personal-1']);
    passed++;
    console.log('  ✓ key view/edit use per-binding capabilities across orgs and prefill rows');
  })();

  await (async () => {
    const { useRoleAdmin } = await import(
      pathToFileURL(path.join(appDir, 'src/views/permissions/useRoleAdmin.js')).href
    );
    const roles = vue.ref([
      { code: 'org-owner', role_domain: 'org', is_system: 1 },
      { code: 'org-admin', role_domain: 'org', is_system: 1 },
      { code: 'repo-admin', role_domain: 'repo', is_system: 1 },
      { code: 'repo-viewer', role_domain: 'repo', is_system: 1 },
      { code: '只读角色', role_domain: 'repo', is_system: 0 },
      { code: 'org-custom', role_domain: 'org', is_system: 0 },
    ]);
    const caps = vue.ref([
      { code: 'org.member.read', domain: 'org' },
      { code: 'repo.code.read', domain: 'repo' },
    ]);
    const admin = useRoleAdmin({
      API: {}, G: { app: { showToast: () => {} } }, orgId: vue.ref('acme'), caps, roles,
      bindings: vue.ref([]), members: vue.ref([]), repos: vue.ref(['a']),
      loadOrg: async () => {}, scopeOf: () => 'org:acme/repo:a', memberAdditionalGrants: () => [],
      reasonText: () => '', t: (k) => k, call: async () => ({}), error: vue.ref(''),
    });
    assert.strictEqual(admin.grantKind.value, 'repo');
    assert.strictEqual(admin.roleDomain.value, 'repo');
    assert.deepStrictEqual(admin.grantRoles.value.map((r) => r.code), ['repo-admin', 'repo-viewer', '只读角色']);
    assert.deepStrictEqual(admin.roleCaps.value.map((c) => c.code), ['repo.code.read']);
    passed++;
    console.log('  ✓ grant roles are repository-only and custom role domain defaults to repo');
  })();

  console.log(`\n${passed} passed`);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
