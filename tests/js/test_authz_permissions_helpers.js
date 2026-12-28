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

  check('个人空间 owner 主角色映射 personal-owner 且不作为附加角色', () => {
    const bindings = [
      { subject_ref: 'grape:1', bundle_code: 'personal-owner', scope_ref: 'org:p1', status: 'active' },
      { subject_ref: 'grape:1', bundle_code: 'custom-a', scope_ref: 'org:p1', status: 'active' },
    ];
    const rows = mod.memberAdditionalGrants({ user_id: '1', role: 'owner' }, bindings, true);
    assert.deepStrictEqual(rows.map((r) => r.bundle_code), ['custom-a']);
    assert.strictEqual(mod.memberOrgConflicts({ user_id: '1', role: 'owner' }, bindings, true).length, 0);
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

  await (async () => {
    function makeToken(sub) {
      const payload = Buffer.from(JSON.stringify({ sub })).toString('base64')
        .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
      return 'x.' + payload + '.y';
    }
    global.localStorage = {
      _store: new Map([['token', makeToken('1001')]]),
      getItem(k) { return this._store.has(k) ? this._store.get(k) : null; },
      setItem(k, v) { this._store.set(k, String(v)); },
      removeItem(k) { this._store.delete(k); },
    };
    global.window = { atob: (s) => Buffer.from(s, 'base64').toString('binary') };
    const bindings = [
      { subject_ref: 'key:9', status: 'active', bundle_code: 'key-9-a', scope_ref: 'org:team',
        capabilities: [{ code: 'org.member.read' }, { code: 'org.member.grant' }] },
      { subject_ref: 'key:9', status: 'active', bundle_code: 'key-9-b', scope_ref: 'org:team/repo:A',
        capabilities: [{ code: 'repo.code.read' }, { code: 'repo.code.push' }] },
    ];
    const allowMap = {
      'org:team|org.member.read': true,
      'org:team|org.member.grant': false,
      'org:team/repo:A|repo.code.read': true,
      'org:team/repo:A|repo.code.push': true,
      'org:team/repo:B|repo.code.read': true,
      'org:team/repo:B|repo.code.push': false,
    };
    const puts = [];
    const toasts = [];
    const failCaps = new Set();
    const api = {
      get: async (url) => {
        if (url.includes('/authz/key-bindings')) return { items: bindings };
        if (url.includes('/authz/repos')) return { items: [{ repo_name: 'A' }, { repo_name: 'B' }] };
        if (url.startsWith('/authz/effective')) {
          const params = new URLSearchParams(url.split('?')[1] || '');
          const key = params.get('scope') + '|' + params.get('capability');
          if (failCaps.has(params.get('capability'))) throw new Error('effective unavailable');
          return { allow: allowMap[key] === true };
        }
        return { items: [] };
      },
    };
    const call = async (method, url, body) => {
      if (method === 'PUT') { puts.push({ url, body }); return {}; }
      return api.get(url);
    };
    const orgId = vue.ref('team');
    const tokens = vue.ref([{ id: '9' }]);
    const caps = vue.ref([
      { code: 'org.member.read', domain: 'org' },
      { code: 'org.member.grant', domain: 'org' },
      { code: 'repo.code.read', domain: 'repo' },
      { code: 'repo.code.push', domain: 'repo' },
    ]);
    const admin = useKeyAdmin({
      API: api, orgId, tokens, caps, call, t: (k) => k,
      G: { app: { showToast: (msg) => toasts.push(msg) } }, orgNameOf: (x) => x, scopeLabel: (x) => x, setTab: () => {},
    });
    await admin.editKey('9');
    const orgRow = admin.keyRows.value[0];
    assert.strictEqual(admin.isKeyCapDisabled(orgRow, 'org.member.grant'), true);
    assert.strictEqual(admin.isKeyCapDisabled(orgRow, 'org.member.read'), false);
    assert.strictEqual(admin.keyCapHint(orgRow, 'org.member.grant'), 'capability_not_owned');
    orgRow.capabilities = ['org.member.read', 'org.member.grant'];
    await admin.saveKeyRow(orgRow);
    assert.strictEqual(puts[0].body.scope, 'org:team');
    assert.deepStrictEqual(puts[0].body.capabilities, ['org.member.read']);

    const allRow = admin.keyNewRow('team', 'repo');
    allRow.repo = '__all__';
    allRow.capabilities = ['repo.code.read', 'repo.code.push'];
    await admin.changeKeyRowRepo(allRow);
    assert.strictEqual(admin.isKeyCapDisabled(allRow, 'repo.code.push'), true);
    assert.strictEqual(admin.isKeyCapDisabled(allRow, 'repo.code.read'), false);
    puts.length = 0;
    await admin.saveKeyRow(allRow);
    assert.deepStrictEqual(puts.map((p) => p.body.scope), ['org:team/repo:A', 'org:team/repo:B']);
    assert.ok(puts.every((p) => JSON.stringify(p.body.capabilities) === JSON.stringify(['repo.code.read'])));

    await admin.editKey('9');
    const rowA = admin.keyRows.value[1];
    await admin.selectAllKeyRow(rowA);
    assert.deepStrictEqual(rowA.capabilities, ['repo.code.read', 'repo.code.push']);

    puts.length = 0;
    toasts.length = 0;
    failCaps.add('repo.code.push');
    await admin.editKey('9');
    const failedRow = admin.keyRows.value[1];
    await admin.saveKeyRow(failedRow);
    assert.strictEqual(puts.length, 0);
    assert.deepStrictEqual(toasts, ['capability_check_failed']);

    failCaps.clear();
    puts.length = 0;
    toasts.length = 0;
    await admin.editKey('9');
    const switchedRow = admin.keyRows.value[0];
    assert.deepStrictEqual(switchedRow.capabilities, ['org.member.read', 'org.member.grant']);
    switchedRow.kind = 'repo';
    await admin.changeKeyRowKind(switchedRow);
    assert.strictEqual(switchedRow.repo, '');
    assert.deepStrictEqual(switchedRow.capabilities, []);
    switchedRow.repo = 'A';
    await admin.changeKeyRowRepo(switchedRow);
    switchedRow.capabilities.push('repo.code.read');
    await admin.saveKeyRow(switchedRow);
    assert.strictEqual(puts.length, 1);
    assert.strictEqual(puts[0].body.scope, 'org:team/repo:A');
    assert.deepStrictEqual(puts[0].body.capabilities, ['repo.code.read']);
    assert.deepStrictEqual(toasts, ['grant_saved']);

    delete global.localStorage;
    delete global.window;
    passed++;
    console.log('  ✓ key admin disables unauthorized capabilities and filters save payload across scopes');
  })();

  console.log(`\n${passed} passed`);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
