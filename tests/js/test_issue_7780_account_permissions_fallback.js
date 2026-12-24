const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEW = path.resolve(__dirname, '../../src/api/frontend/app/src/views/AccountView.vue');
const src = fs.readFileSync(VIEW, 'utf8');
const start = src.indexOf('function orgNameOf(orgId)');
const end = src.indexOf('function bindingSource(grantedBy)');
assert.ok(start >= 0 && end > start, 'AccountView orgNameOf/myPermissionGroups missing');
const slice = src.slice(start, end);

function loadAccountPermissions(t) {
  const ref = (v) => ({ value: v });
  const computed = (fn) => ({
    get value() {
      return fn();
    },
  });
  return new Function(
    't',
    'ref',
    'computed',
    slice +
      '\nreturn { orgNameOf: orgNameOf, myPermissions: myPermissions, myPermissionGroups: myPermissionGroups };'
  )(t, ref, computed);
}

const t = (key) => (key === 'platform_scope' ? 'Platform' : key);
const api = loadAccountPermissions(t);

assert.strictEqual(api.orgNameOf('platform'), 'Platform');
assert.strictEqual(api.orgNameOf('acme'), 'acme');
assert.strictEqual(api.orgNameOf(null), '');

api.myPermissions.value = [
  { scope_ref: 'platform', bundle_code: 'platform-admin', scope_org: '' },
  { scope_ref: 'org:acme', bundle_code: 'org-owner', scope_org: '' },
  { scope_ref: 'org:acme/repo:web', bundle_code: 'repo-writer', scope_org: '', scope_repo: 'web' },
  { scope_ref: 'org:acme/repo:api', bundle_code: 'repo-writer', scope_org: 'Acme Org', scope_repo: 'api' },
  { scope_ref: 'org:acme', bundle_code: 'org-owner', scope_org: '' },
];

const groups = api.myPermissionGroups.value;
assert.deepStrictEqual(Object.keys(groups).sort(), ['Acme Org', 'Platform', 'acme'].sort());
assert.strictEqual(groups.Platform.roles.length, 1);
assert.deepStrictEqual(groups.Platform.repos, {});
assert.strictEqual(groups.acme.roles.length, 1);
assert.deepStrictEqual(Object.keys(groups.acme.repos), ['web']);
assert.strictEqual(groups.acme.repos.web.length, 1);
assert.strictEqual(groups['Acme Org'].roles.length, 0);
assert.deepStrictEqual(Object.keys(groups['Acme Org'].repos), ['api']);
assert.strictEqual(groups['Acme Org'].repos.api.length, 1);

console.log('test_issue_7780_account_permissions_fallback: passed');