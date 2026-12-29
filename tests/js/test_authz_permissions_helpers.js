/*
 * 权限页 helpers/useRoleAdmin：分组纯函数与角色/成员接口接线断言。
 */
const assert = require('assert');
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

  check('个人空间 owner 主角色映射 personal-owner 且不作为附加角色', () => {
    const bindings = [
      { subject_ref: 'grape:1', bundle_code: 'personal-owner', scope_ref: 'org:p1', status: 'active' },
      { subject_ref: 'grape:1', bundle_code: 'custom-a', scope_ref: 'org:p1', status: 'active' },
    ];
    const rows = mod.memberAdditionalGrants({ user_id: '1', role: 'owner' }, bindings, true);
    assert.deepStrictEqual(rows.map((r) => r.bundle_code), ['custom-a']);
    assert.strictEqual(mod.memberOrgConflicts({ user_id: '1', role: 'owner' }, bindings, true).length, 0);
  });

  check('api key row scopes cover org, repo and all-repo intersection', () => {
    assert.deepStrictEqual(
      mod.keyRowScopes({ org_id: 'acme', kind: 'org' }, []),
      ['org:acme'],
    );
    assert.deepStrictEqual(
      mod.keyRowScopes({ org_id: 'acme', kind: 'repo', repo: 'web' }, ['web', 'api']),
      ['org:acme/repo:web'],
    );
    assert.deepStrictEqual(
      mod.keyRowScopes({ org_id: 'acme', kind: 'repo', repo: '__all__' }, ['web', 'api']),
      ['org:acme/repo:web', 'org:acme/repo:api'],
    );
    assert.deepStrictEqual(
      mod.keyRowScopes({ org_id: 'acme', kind: 'repo', repo: '' }, ['web']),
      [],
    );
  });

  check('capability gate aggregates scopes into allowed/denied/error/loading/no_scope', () => {
    const allow = (scope, code, decision) => ({
      [mod.capabilityKey(scope, code)]: { allow: false, error: false, loading: false, ...decision },
    });
    const scopes = ['org:acme/repo:A', 'org:acme/repo:B'];
    const code = 'repo.code.read';
    const decisions = {
      ...allow('org:acme/repo:A', code, { allow: true }),
      ...allow('org:acme/repo:B', code, { allow: true }),
    };
    assert.strictEqual(mod.capabilityState(decisions, scopes, code), 'allowed');
    assert.deepStrictEqual(
      mod.filterGrantableCapabilities(decisions, scopes, [code, 'repo.code.push']),
      [code],
    );
    decisions[mod.capabilityKey('org:acme/repo:B', code)] = { allow: false, error: false, loading: false };
    assert.strictEqual(mod.capabilityState(decisions, scopes, code), 'denied');
    decisions[mod.capabilityKey('org:acme/repo:B', code)] = { allow: false, error: true, loading: false };
    assert.strictEqual(mod.capabilityState(decisions, scopes, code), 'error');
    delete decisions[mod.capabilityKey('org:acme/repo:B', code)];
    assert.strictEqual(mod.capabilityState(decisions, scopes, code), 'loading');
    assert.strictEqual(mod.capabilityState(decisions, [], code), 'no_scope');
  });

  check('capability filter keeps only intersection of all scopes', () => {
    const decisions = {
      [mod.capabilityKey('org:acme/repo:A', 'repo.code.read')]: { allow: true, error: false, loading: false },
      [mod.capabilityKey('org:acme/repo:B', 'repo.code.read')]: { allow: true, error: false, loading: false },
      [mod.capabilityKey('org:acme/repo:A', 'repo.code.push')]: { allow: true, error: false, loading: false },
      [mod.capabilityKey('org:acme/repo:B', 'repo.code.push')]: { allow: false, error: false, loading: false },
    };
    assert.deepStrictEqual(
      mod.filterGrantableCapabilities(
        decisions,
        ['org:acme/repo:A', 'org:acme/repo:B'],
        ['repo.code.read', 'repo.code.push'],
      ),
      ['repo.code.read'],
    );
    assert.strictEqual(
      mod.capabilitiesUnverified(decisions, ['org:acme/repo:A', 'org:acme/repo:B'], ['repo.code.read']),
      false,
    );
    decisions[mod.capabilityKey('org:acme/repo:B', 'repo.code.read')] = { allow: false, error: true, loading: false };
    assert.strictEqual(
      mod.capabilitiesUnverified(decisions, ['org:acme/repo:A', 'org:acme/repo:B'], ['repo.code.read']),
      true,
    );
    decisions[mod.capabilityKey('org:acme/repo:B', 'repo.code.read')] = { allow: false, error: false, loading: true };
    assert.strictEqual(
      mod.capabilitiesUnverified(decisions, ['org:acme/repo:A', 'org:acme/repo:B'], ['repo.code.read']),
      true,
    );
  });

  const appDir = path.resolve(__dirname, '../../src/api/frontend/app');
  const vue = await import(pathToFileURL(path.join(appDir, 'node_modules/vue/dist/vue.runtime.esm-bundler.js')).href);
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
    const calls = [];
    const admin = useRoleAdmin({
      API: {}, G: { app: { showToast: () => {} } }, orgId: vue.ref('acme'), caps, roles,
      bindings: vue.ref([]), members: vue.ref([]), repos: vue.ref(['a']),
      loadOrg: async () => {}, scopeOf: () => 'org:acme/repo:a', memberAdditionalGrants: () => [],
      reasonText: () => '', t: (k) => k,
      call: async (method, url, body) => { calls.push({ method, url, body }); return {}; },
      error: vue.ref(''),
    });
    assert.strictEqual(admin.grantKind.value, 'repo');
    assert.strictEqual(admin.roleDomain.value, 'repo');
    assert.deepStrictEqual(admin.grantRoles.value.map((r) => r.code), ['repo-admin', 'repo-viewer', '只读角色']);
    assert.deepStrictEqual(admin.roleCaps.value.map((c) => c.code), ['repo.code.read']);
    await admin.revokeBinding('u1', 'repo-viewer', '');
    assert.strictEqual(calls[0].method, 'POST');
    assert.strictEqual(calls[0].url, '/authz/bindings');
    assert.strictEqual(calls[0].body.op, 'revoke');
    assert.strictEqual(calls[0].body.scope, 'org:acme');
    passed++;
    console.log('  ✓ grant roles are repository-only and custom role domain defaults to repo');
  })();

  console.log(`\n${passed} passed`);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
