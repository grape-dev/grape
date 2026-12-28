/*
 * Issue #7916: 个人空间权限页只读，不显示移除/清空角色操作，并在 owner 缺失时显示恢复入口。
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

const ROOT = path.resolve(__dirname, '../..');
const APP = path.join(ROOT, 'src/api/frontend/app');
const VIEW = path.join(APP, 'src/views/PermissionsView.vue');
const ZH = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'src/api/frontend/shell/locales/zh/permissions.json'), 'utf8'));

function makeToken(sub) {
  const payload = Buffer.from(JSON.stringify({ sub })).toString('base64')
    .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  return 'x.' + payload + '.y';
}

function translate(key, params) {
  const name = String(key || '').replace(/^permissions\./, '');
  let out = ZH[name] || String(key || '');
  for (const [k, v] of Object.entries(params || {})) {
    out = out.split('{' + k + '}').join(String(v));
  }
  return out;
}

function texts(node, acc) {
  acc = acc || [];
  if (node && node.type === 'text') acc.push(node.text);
  for (const c of (node && node.children) || []) texts(c, acc);
  return acc;
}

function elements(node, acc) {
  acc = acc || [];
  if (node && node.type === 'element') acc.push(node);
  for (const c of (node && node.children) || []) elements(c, acc);
  return acc;
}

function visibleText(container) {
  return texts(container).join(' ').replace(/\s+/g, ' ').trim();
}

function installGlobals() {
  const store = new Map([
    ['token', makeToken('1001')],
    ['current_org_id', 'p1'],
  ]);
  const calls = [];
  const locationObj = {
    pathname: '/permissions/org/members', hash: '', search: '',
    href: 'http://localhost/permissions/org/members',
  };
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => {
      const removed = store.has(k);
      store.delete(k);
      return removed;
    },
  };
  globalThis.location = locationObj;
  globalThis.history = { state: null, replaceState() {} };
  globalThis.window = {
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
    confirm: () => true,
    location: locationObj,
    history: globalThis.history,
  };
  globalThis.document = { getElementById: () => ({ textContent: '' }) };
  globalThis.I18N = { getLang: () => 'zh', t: translate };
  globalThis.app = { showToast() {}, _accountGoBack() {}, nav() {} };
  const caps = [
    { code: 'org.member.read', domain: 'org', name_zh: '读取成员' },
    { code: 'org.member.grant', domain: 'org', name_zh: '授权成员' },
    { code: 'org.role.grant', domain: 'org', name_zh: '授权角色' },
    { code: 'repo.code.read', domain: 'repo', name_zh: '读代码', mutating: false },
  ];
  globalThis.API = {
    async get(url) {
      calls.push('GET ' + url);
      if (url === '/orgs') {
        return { orgs: [{ id: 'p1', name: 'Personal One', slug: 'personal-one', role: 'owner', is_personal: true }] };
      }
      if (url.startsWith('/authz/effective')) return { allow: true, reason: 'granted' };
      if (url === '/authz/capabilities') return { items: caps };
      if (url === '/authz/api-tokens') return { items: [] };
      if (url === '/authz/key-bindings') return { items: [] };
      if (url === '/orgs/p1/personal-owner') {
        return {
          org_id: 'p1', owner_id: '1001', is_personal: true,
          needs_restore: true, can_restore: true,
          has_owner_role: true, has_personal_owner_binding: false,
        };
      }
      if (url.startsWith('/authz/members')) {
        return { items: [{ user_id: '1001', username: 'owner', role: 'owner' }] };
      }
      if (url.startsWith('/authz/repos')) return { items: [] };
      if (url.startsWith('/authz/roles')) return { items: [] };
      if (url.startsWith('/authz/bindings')) {
        return { items: [
          { subject_ref: 'grape:1001', status: 'active', scope_ref: 'org:p1', bundle_code: 'personal-owner' },
          { subject_ref: 'grape:1001', status: 'active', scope_ref: 'org:p1/repo:a', bundle_code: 'repo-admin' },
        ] };
      }
      return { items: [] };
    },
    async post(url) { calls.push('POST ' + url); return { ok: true }; },
    async put() { return {}; },
    async patch() { return {}; },
    async del() { return {}; },
  };
  return calls;
}

let nextTick;

(async () => {
  const { parse, compileScript } = require(path.join(APP, 'node_modules/@vue/compiler-sfc'));
  const source = fs.readFileSync(VIEW, 'utf8');
  const { descriptor, errors } = parse(source, { filename: VIEW });
  assert.strictEqual(errors.length, 0, 'PermissionsView.vue 解析失败: ' + errors.join('; '));
  const compiled = compileScript(descriptor, { id: 'perm7916', inlineTemplate: true });
  const tmp = path.join(path.dirname(VIEW), '.tmp_perm7916_' + process.pid + '.mjs');
  fs.writeFileSync(tmp, compiled.content);
  let Comp;
  let vue;
  try {
    vue = await import(pathToFileURL(path.join(APP, 'node_modules/vue/index.mjs')).href);
    Comp = (await import(pathToFileURL(tmp).href)).default;
  } finally {
    fs.unlinkSync(tmp);
  }
  nextTick = vue.nextTick;
  const renderer = vue.createRenderer({
    patchProp(el, key, prev, next) {
      el.props[key] = next;
      if (key === 'value') el.value = next == null ? '' : String(next);
    },
    insert(child, parent, anchor) {
      child.parent = parent;
      if (anchor) {
        const i = parent.children.indexOf(anchor);
        parent.children.splice(i < 0 ? parent.children.length : i, 0, child);
      } else {
        parent.children.push(child);
      }
    },
    remove(child) {
      const p = child.parent;
      if (!p) return;
      const i = p.children.indexOf(child);
      if (i >= 0) p.children.splice(i, 1);
      child.parent = null;
    },
    createElement(tag) {
      const el = {
        type: 'element', tag, props: {}, children: [], parent: null, value: '',
        multiple: false, addEventListener() {}, removeEventListener() {},
      };
      Object.defineProperty(el, 'options', {
        get() { return this.children.filter((c) => c && c.tag === 'option'); },
      });
      return el;
    },
    createText(text) { return { type: 'text', text: String(text), parent: null }; },
    createComment(text) { return { type: 'comment', text: String(text || ''), parent: null }; },
    setText(node, text) { node.text = String(text); },
    setElementText(el, text) {
      el.children = [{ type: 'text', text: String(text), parent: el }];
    },
    parentNode(node) { return node.parent; },
    nextSibling(node) {
      const p = node.parent;
      if (!p) return null;
      const i = p.children.indexOf(node);
      return p.children[i + 1] || null;
    },
    querySelector() { return null; },
    setScopeId(el, id) { el.props['data-scope'] = id; },
    insertStaticContent() {},
  });

  const calls = installGlobals();
  const container = {
    type: 'element', tag: 'div', props: {}, children: [], parent: null, value: '',
  };
  const app = renderer.createApp(Comp, { initialTab: 'org' });
  app.mount(container);
  for (let i = 0; i < 30; i += 1) {
    await Promise.resolve();
    await nextTick();
  }

  const text = visibleText(container);
  const els = elements(container);
  const removeLinks = els.filter((el) => el.tag === 'a' && texts(el).join('').includes(ZH.remove));
  const clearButtons = els.filter((el) => el.tag === 'button'
    && texts(el).join('').includes(ZH.clear_additional_roles));
  const restoreButton = els.find((el) => el.tag === 'button'
    && texts(el).join('').includes(ZH.restore_personal_owner));
  assert.ok(text.includes(ZH.personal_space_title), '应渲染个人空间卡片');
  assert.ok(text.includes(ZH.member_list), '应只读展示成员列表');
  assert.strictEqual(removeLinks.length, 0, '个人空间不应展示移除操作');
  assert.strictEqual(clearButtons.length, 0, '个人空间不应展示清空附加角色按钮');
  assert.ok(restoreButton, '缺失 personal-owner 时应展示恢复按钮');
  assert.ok(calls.includes('GET /orgs/p1/personal-owner'), '应查询 personal-owner 恢复状态');
  app.unmount();
  console.log('  ✓ personal permissions view is read-only and exposes restore entry');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
