const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const VIEWS = path.resolve(__dirname, '../../src/api/frontend/app/src/views');

function imp(rel) {
  return import(pathToFileURL(path.join(VIEWS, rel)).href);
}

let passed = 0;
async function check(name, fn) {
  await fn();
  passed += 1;
  console.log('  ✓ ' + name);
}

function translator(prefix) {
  return (key, params) => {
    if (params && params.count !== undefined) return key + ':' + params.count;
    if (params && params.code !== undefined) return key + ':' + params.code;
    if (params && params.name !== undefined) return key + ':' + params.name;
    if (params && params.label !== undefined) return key + ':' + params.label;
    return prefix ? prefix + key : key;
  };
}

(async () => {
  const catalog = await imp('permissions/permissionCatalog.js');
  const keyOps = await imp('permissions/keyAdminOps.js');
  const roleOps = await imp('permissions/roleAdminOps.js');

  await check('目录文案只暴露语言包 key，模块不再导出双语数组', () => {
    catalog.PERMISSION_CATALOGS.forEach((item) => {
      assert.ok(/^catalog_.*_label$/.test(item.labelKey), `${item.id} 缺少 labelKey`);
      assert.ok(/^catalog_.*_desc$/.test(item.descKey), `${item.id} 缺少 descKey`);
      assert.ok(!('label' in item), `${item.id} 不应内联 label`);
      assert.ok(!('desc' in item), `${item.id} 不应内联 desc`);
    });
    assert.ok(!('catalogDefaultCodes' in catalog), '未使用导出 catalogDefaultCodes 应已删除');
  });

  await check('范围整体加载失败时同样标记 partial 并阻断提交', async () => {
    const builder = { loading: false, error: '', partial: false, orgs: [], repos: [] };
    await keyOps.loadKeyBuilderScopes({
      builder,
      API: { async get() { throw new Error('orgs api failed'); } },
      t: (key) => key,
      reposByOrg: new Map(),
    });
    assert.strictEqual(builder.partial, true);
    assert.strictEqual(builder.loading, false);
    assert.notStrictEqual(keyOps.keyBuilderCanSubmit(builder, catalog.PERMISSION_CATALOGS), true);
  });

  await check('common.operation_failed 与 api_keys_title 在 zh/en 语言包可解析', async () => {
    const helpers = await imp('permissions/helpers.js');
    for (const lang of ['zh', 'en']) {
      const appPack = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/' + lang + '/app.json'), 'utf8'));
      const commonPack = JSON.parse(fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/shell/locales/' + lang + '/common.json'), 'utf8'));
      assert.ok(appPack.account && appPack.account.api_keys_title, lang + '.account.api_keys_title 缺失');
      assert.ok(commonPack.operation_failed, lang + '.common.operation_failed 缺失');
      const G = {
        I18N: {
          t(fullKey) {
            const parts = String(fullKey).split('.');
            let node = parts[0] === 'app' ? appPack : parts[0] === 'common' ? commonPack : null;
            if (!node) return fullKey;
            for (const part of parts.slice(1)) {
              if (!node || typeof node !== 'object' || !(part in node)) return fullKey;
              node = node[part];
            }
            return typeof node === 'string' ? node : fullKey;
          },
        },
      };
      const t = helpers.createTranslator(G, { accountFirst: true });
      assert.strictEqual(t('api_keys_title'), appPack.account.api_keys_title);
      assert.strictEqual(t('common.operation_failed'), commonPack.operation_failed);
      assert.notStrictEqual(t('common.operation_failed'), 'common.operation_failed');
    }
  });

  await check('范围加载部分失败时标记 partial 并给出错误提示，不静默吞掉', async () => {
    const builder = { loading: false, error: '', partial: false, orgs: [], repos: [] };
    const reposByOrg = new Map();
    let warns = 0;
    await keyOps.loadKeyBuilderScopes({
      builder,
      API: {
        async get(url) {
          if (url === '/orgs') return [{ id: 'o1' }];
          throw new Error('repo api failed');
        },
      },
      t: (key) => key,
      reposByOrg,
      warn() { warns += 1; },
    });
    assert.strictEqual(builder.partial, true);
    assert.strictEqual(builder.error, 'load_failed');
    assert.strictEqual(warns, 1);
    assert.strictEqual(builder.loading, false);
  });

  const catalogs = catalog.PERMISSION_CATALOGS;
  const buildBuilder = (over) => {
    const builder = {
      open: true, name: ' ci-key ', validity: '90', loading: false, busy: false, error: '',
      partial: false, caps: ['repo.code.read', 'repo.code.push'],
      orgs: [{ id: 'o1', name: 'Org1' }], repos: [{ orgId: 'o1', name: 'demo' }],
      orgId: 'o1', repoRef: '',
    };
    return Object.assign(builder, over || {});
  };

  await check('builder.partial 时阻断提交且不发起请求', async () => {
    const builder = buildBuilder({ partial: true });
    assert.strictEqual(keyOps.keyBuilderCanSubmit(builder, catalogs), false);
    let posts = 0;
    const ok = await keyOps.submitKeyBuilder({
      builder, applicableCatalogs: catalogs, expiresAt: '2027-01-01T00:00:00.000Z',
      secret: { open: false }, API: { post() { posts += 1; } },
      document: { body: { style: { overflow: 'hidden' } } }, originalOverflow: '',
      t: translator(), reload() { throw new Error('不应重载'); },
    });
    assert.strictEqual(ok, false);
    assert.strictEqual(posts, 0);
  });

  await check('Key 生成成功提交携带按范围去重的 grants 并展示明文', async () => {
    const builder = buildBuilder();
    const secret = { open: false, plaintext: '', name: '', granted: '' };
    const posts = [];
    let reloads = 0;
    const ok = await keyOps.submitKeyBuilder({
      builder, applicableCatalogs: catalogs, expiresAt: '2027-01-01T00:00:00.000Z',
      secret,
      API: { post(url, payload) { posts.push({ url, payload }); return Promise.resolve({ plaintext: 'grape_sk_secret', name: 'ci-key', grant_count: 2 }); } },
      document: { body: { style: { overflow: 'hidden' } } }, originalOverflow: '',
      t: translator(), reload() { reloads += 1; },
    });
    assert.strictEqual(ok, true);
    assert.strictEqual(posts.length, 1);
    assert.strictEqual(posts[0].url, '/settings/api-keys');
    assert.deepStrictEqual(posts[0].payload, {
      name: 'ci-key', valid_until: '2027-01-01T00:00:00.000Z',
      grants: [{ org_id: 'o1', scope: 'org:o1/repo:demo', capabilities: ['repo.code.read', 'repo.code.push'] }],
    });
    assert.strictEqual(builder.open, false);
    assert.strictEqual(builder.busy, false);
    assert.strictEqual(secret.open, true);
    assert.strictEqual(secret.plaintext, 'grape_sk_secret');
    assert.strictEqual(secret.granted, 'permission_key_granted:2');
    assert.strictEqual(reloads, 1);
  });

  await check('Key 生成失败保留抽屉并暴露错误信息', async () => {
    const builder = buildBuilder();
    const secret = { open: false, plaintext: 'keep', name: '', granted: '' };
    let reloads = 0;
    const ok = await keyOps.submitKeyBuilder({
      builder, applicableCatalogs: catalogs, expiresAt: '2027-01-01T00:00:00.000Z',
      secret, API: { post() { return Promise.reject(new Error('quota exceeded')); } },
      document: { body: { style: { overflow: 'hidden' } } }, originalOverflow: '',
      t: translator(), reload() { reloads += 1; },
    });
    assert.strictEqual(ok, false);
    assert.strictEqual(builder.open, true);
    assert.strictEqual(builder.busy, false);
    assert.strictEqual(builder.error, 'quota exceeded');
    assert.strictEqual(secret.open, false);
    assert.strictEqual(reloads, 0);
  });

  await check('撤销 Key 确认后删除成功并刷新列表', async () => {
    const confirms = [];
    const toasts = [];
    const dels = [];
    let reloads = 0;
    const app = {
      showConfirm(message, onConfirm, opts) { confirms.push({ message, onConfirm, opts }); },
      showToast(message) { toasts.push(message); },
    };
    keyOps.revokeKeyFlow({ id: 'k1', name: 'ci-key' }, {
      API: { del(url) { dels.push(url); return Promise.resolve({}); } },
      app, t: translator(), reload() { reloads += 1; },
    });
    assert.strictEqual(confirms.length, 1);
    assert.strictEqual(confirms[0].message, 'revoke_key_confirm:ci-key');
    assert.strictEqual(confirms[0].opts.danger, true);
    await confirms[0].onConfirm();
    assert.deepStrictEqual(dels, ['/settings/api-keys/k1']);
    assert.deepStrictEqual(toasts, ['revoked']);
    assert.strictEqual(reloads, 1);
  });

  await check('撤销 Key 删除失败时提示错误且不刷新列表', async () => {
    const confirms = [];
    const toasts = [];
    let reloads = 0;
    keyOps.revokeKeyFlow({ id: 'k2', name: 'broken' }, {
      API: { del() { return Promise.reject(new Error('delete denied')); } },
      app: {
        showConfirm(_m, onConfirm) { confirms.push(onConfirm); },
        showToast(message) { toasts.push(message); },
      },
      t: translator(), reload() { reloads += 1; },
    });
    await confirms[0]();
    assert.deepStrictEqual(toasts, ['delete denied']);
    assert.strictEqual(reloads, 0);
  });

  await check('角色保存只提交已识别能力点并刷新组织数据', async () => {
    const calls = [];
    const toasts = [];
    let reloads = 0;
    await roleOps.saveRoleFlow({
      call(method, url, body) { calls.push({ method, url, body }); return Promise.resolve({}); },
      notify: (m) => toasts.push(m),
      t: translator(),
      roleCode: { value: 'repo-writer' },
      orgId: { value: 'org-1' },
      picked: { value: ['repo.code.read', 'repo.code.push', 'bad.cap'] },
      roleCapCodes: new Set(['repo.code.read', 'repo.code.push']),
      loadOrg() { reloads += 1; return Promise.resolve(); },
    });
    assert.strictEqual(calls.length, 1);
    assert.strictEqual(calls[0].method, 'PUT');
    assert.strictEqual(calls[0].url, '/authz/roles/repo-writer');
    assert.deepStrictEqual(calls[0].body, {
      code: 'repo-writer', org_id: 'org-1', selector: null,
      capabilities: ['repo.code.read', 'repo.code.push'],
    });
    assert.deepStrictEqual(toasts, ['role_saved:repo-writer']);
    assert.strictEqual(reloads, 1);
  });

  await check('删除角色确认回调全程捕获异步失败并提示', async () => {
    const confirms = [];
    const toasts = [];
    const error = { value: '' };
    let reloads = 0;
    roleOps.removeRoleFlow({
      code: 'repo-writer', orgId: 'org-1',
      call() { return Promise.reject(Object.assign(new Error('in use'), { error_code: 'role_in_use' })); },
      loadOrg() { reloads += 1; return Promise.resolve(); },
      error, notify: (m) => toasts.push(m), t: translator(),
      showConfirm(message, onConfirm) { confirms.push({ message, onConfirm }); },
    });
    assert.strictEqual(confirms.length, 1);
    assert.strictEqual(confirms[0].message, 'confirm_delete_role:repo-writer');
    await confirms[0].onConfirm();
    assert.strictEqual(error.value, 'role_in_use');
    assert.deepStrictEqual(toasts, ['role_in_use']);
    assert.strictEqual(reloads, 1);
  });

  await check('删除角色成功后调用删除接口并刷新', async () => {
    const confirms = [];
    const calls = [];
    let reloads = 0;
    roleOps.removeRoleFlow({
      code: 'repo-writer', orgId: 'org-1',
      call(method, url) { calls.push([method, url]); return Promise.resolve({}); },
      loadOrg() { reloads += 1; return Promise.resolve(); },
      error: { value: '' }, notify() {}, t: translator(),
      showConfirm(_m, onConfirm) { confirms.push(onConfirm); },
    });
    await confirms[0]();
    assert.deepStrictEqual(calls, [['DEL', '/authz/roles/repo-writer?org_id=org-1']]);
    assert.strictEqual(reloads, 1);
  });

  await check('切换成员角色异步失败被捕获而非未处理拒绝', async () => {
    const confirms = [];
    const toasts = [];
    const error = { value: '' };
    roleOps.changeMemberRoleFlow({
      member: { user_id: 'u1', username: 'alice', role: 'member' },
      orgId: 'org-1',
      call() { return Promise.reject(new Error('forbidden')); },
      loadOrg() { return Promise.resolve(); },
      error, notify: (m) => toasts.push(m), t: translator(),
      showConfirm(message, onConfirm) { confirms.push({ message, onConfirm }); },
    });
    assert.strictEqual(confirms[0].message, 'confirm_set_role:alice');
    await confirms[0].onConfirm();
    assert.strictEqual(error.value, 'forbidden');
    assert.deepStrictEqual(toasts, ['forbidden']);
  });

  await check('切换成员角色成功提交 PATCH 并提示更新结果', async () => {
    const confirms = [];
    const calls = [];
    const toasts = [];
    let reloads = 0;
    roleOps.changeMemberRoleFlow({
      member: { user_id: 'u1', username: 'alice', role: 'member' },
      orgId: 'org-1',
      call(method, url, body) { calls.push({ method, url, body }); return Promise.resolve({}); },
      loadOrg() { reloads += 1; return Promise.resolve(); },
      error: { value: '' }, notify: (m) => toasts.push(m), t: translator(),
      showConfirm(_m, onConfirm) { confirms.push(onConfirm); },
    });
    await confirms[0]();
    assert.strictEqual(calls[0].method, 'PATCH');
    assert.strictEqual(calls[0].url, '/orgs/org-1/members/u1');
    assert.deepStrictEqual(calls[0].body, { role: 'admin' });
    assert.ok(toasts[0].indexOf('role_updated') === 0);
    assert.strictEqual(reloads, 1);
  });

  await check('临期阈值未决时不判 expiring、下发后可判定，且视图不硬编码 7 天', async () => {
    const helpers = await imp('permissions/helpers.js');
    const now = Date.parse('2026-12-29T00:00:00Z');
    assert.strictEqual(helpers.apiKeyExpiringThresholdMs(null), null);
    assert.strictEqual(helpers.apiKeyExpiringSoon('2026-12-31T00:00:00Z', now, null), false);
    const configuredDays = 3;
    assert.strictEqual(helpers.apiKeyExpiringThresholdMs(configuredDays), configuredDays * helpers.DAY_MS);
    assert.strictEqual(helpers.apiKeyExpiringSoon('2026-12-31T00:00:00Z', now, configuredDays), true);
    assert.strictEqual(helpers.apiKeyExpiringSoon('2026-12-20T00:00:00Z', now, configuredDays), false);
    const viewSrc = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/AccountApiKeys.vue'), 'utf8');
    assert.ok(viewSrc.includes('expiring_soon_days'));
    assert.ok(!viewSrc.includes('7 * DAY'));
  });

  await check('key-bindings 失败不静默且剩余小时使用专用 locale key', async () => {
    const viewSrc = fs.readFileSync(path.resolve(__dirname, '../../src/api/frontend/app/src/views/AccountApiKeys.vue'), 'utf8');
    assert.ok(!viewSrc.includes("G.API.get('/authz/key-bindings').catch(function () { return { items: [] } })"));
    assert.ok(viewSrc.includes('bindingsError'));
    assert.ok(viewSrc.includes('ux_key_bindings_partial_failed'));
    assert.ok(viewSrc.includes("t('ux_key_remaining_hours'"));
    for (const lang of ['zh', 'en']) {
      const locale = JSON.parse(fs.readFileSync(path.resolve(__dirname, `../../src/api/frontend/shell/locales/${lang}/app.json`), 'utf8'));
      assert.ok(locale.account && locale.account.ux_key_remaining_hours);
      assert.ok(locale.account && locale.account.ux_key_bindings_partial_failed);
    }
  });

  console.log('\n  ' + passed + ' passed');
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
