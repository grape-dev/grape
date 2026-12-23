/*
 * 权限页无组织读权限分支行为用例：
 * 编译并渲染 PermissionsView，实际执行 setup/onMounted 与接口 mock，
 * 断言无 org.member.read 时组织页展示 hint、隐藏角色/成员区块，
 * 个人页签 API Key 区块仍渲染且初始化结果（token 列表/默认选中/授权范围）可见。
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

function installGlobals({ allowOrgRead }) {
  const store = new Map([
    ['token', makeToken('1001')],
    ['current_org_id', 'org-1'],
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
        return { orgs: [{ id: 'org-1', name: 'Org One', slug: 'org-one', role: 'member', is_personal: false }] };
      }
      if (url.startsWith('/authz/effective')) {
        const capability = new URLSearchParams(url.split('?')[1] || '').get('capability') || '';
        const allow = !!allowOrgRead
          && ['org.member.read', 'org.member.grant', 'org.role.grant'].includes(capability);
        return { allow, reason: allow ? 'granted' : 'no grant' };
      }
      if (url === '/authz/capabilities') return { items: caps };
      if (url === '/authz/api-tokens') {
        return { items: [{ id: 'tok-1', name: 'ci-token', created_at: '2026-12-01' }] };
      }
      if (url === '/authz/key-bindings') {
        return { items: [{
          subject_ref: 'key:tok-1', status: 'active', scope_ref: 'org:org-1',
          bundle_code: 'custom', capabilities: [{ code: 'repo.code.read' }],
        }] };
      }
      if (url.startsWith('/authz/members')) return { items: [] };
      if (url.startsWith('/authz/repos')) return { items: [] };
      if (url.startsWith('/authz/roles')) return { items: [] };
      if (url.startsWith('/authz/bindings')) return { items: [] };
      return { items: [] };
    },
    async post() { return {}; },
    async put() { return {}; },
    async patch() { return {}; },
    async del() { return {}; },
  };
  return calls;
}

async function flush() {
  for (let i = 0; i < 30; i += 1) {
    await Promise.resolve();
    await nextTick();
  }
}

async function mountComponent(renderer, Comp, initialTab, fixture) {
  const calls = installGlobals(fixture);
  const container = {
    type: 'element', tag: 'div', props: {}, children: [], parent: null, value: '',
  };
  const app = renderer.createApp(Comp, { initialTab });
  app.mount(container);
  await flush();
  return { container, calls, app };
}

let nextTick;

(async () => {
  const { parse, compileScript } = require(path.join(APP, 'node_modules/@vue/compiler-sfc'));
  const source = fs.readFileSync(VIEW, 'utf8');
  const { descriptor, errors } = parse(source, { filename: VIEW });
  assert.strictEqual(errors.length, 0, 'PermissionsView.vue 解析失败: ' + errors.join('; '));
  const compiled = compileScript(descriptor, { id: 'permtest', inlineTemplate: true });
  const tmp = path.join(path.dirname(VIEW), '.tmp_perm_behavior_' + process.pid + '.mjs');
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

  let passed = 0;
  function check(name, fn) {
    fn();
    passed++;
    console.log('  ✓ ' + name);
  }

  const noReadOrg = await mountComponent(renderer, Comp, 'org', { allowOrgRead: false });
  const orgText = visibleText(noReadOrg.container);
  check('无组织读权限：组织页展示 org_no_access_hint，且不渲染角色/成员区块', () => {
    assert.ok(orgText.includes(ZH.org_no_access_hint),
      '组织页未显示 org_no_access_hint，实际文本: ' + orgText);
    assert.ok(!orgText.includes(ZH.roles_permissions), '角色区块不应渲染');
    assert.ok(!orgText.includes(ZH.member_management), '成员区块不应渲染');
    assert.ok(!orgText.includes(ZH.apikey_list), '个人 API Key 区块不应出现在组织页');
  });
  check('无组织读权限：组织页仍执行个人权限/API Key 初始化', () => {
    assert.ok(noReadOrg.calls.includes('GET /authz/capabilities'));
    assert.ok(noReadOrg.calls.includes('GET /authz/api-tokens'));
    assert.ok(noReadOrg.calls.includes('GET /authz/key-bindings'));
  });
  noReadOrg.app.unmount();

  const fullOrg = await mountComponent(renderer, Comp, 'org', { allowOrgRead: true });
  const fullOrgText = visibleText(fullOrg.container);
  check('有组织读权限：组织页渲染角色/成员区块且不显示 hint', () => {
    assert.ok(fullOrgText.includes(ZH.roles_permissions), '角色区块应渲染');
    assert.ok(fullOrgText.includes(ZH.member_management), '成员区块应渲染');
    assert.ok(!fullOrgText.includes(ZH.org_no_access_hint), '不应显示无权限提示');
    const orgCapSelect = elements(fullOrg.container).find((el) =>
      el.tag === 'select' && el.options.some((o) => String(o.props.value) === 'org.member.read'));
    assert.ok(orgCapSelect, '组织页应渲染权限点校验下拉框');
    assert.strictEqual(orgCapSelect.selectedIndex, 0,
      'orgVerifyCap 应在 caps 加载后默认选中第一个权限点');
  });
  fullOrg.app.unmount();

  const noReadPersonal = await mountComponent(renderer, Comp, 'personal', { allowOrgRead: false });
  const personalText = visibleText(noReadPersonal.container);
  check('无组织读权限：个人页签保留 API Key 列表与初始化结果', () => {
    assert.ok(personalText.includes(ZH.apikey_list), '个人页签应渲染 API Key 列表');
    assert.ok(personalText.includes('ci-token'), '应渲出 API Key 名称');
    assert.ok(personalText.includes('Org One'), '应渲出 API Key 授权范围对应的组织名');
    assert.ok(!personalText.includes(ZH.org_no_access_hint), '个人页签不应显示组织无权限提示');
    const options = elements(noReadPersonal.container)
      .filter((el) => el.tag === 'option' && String(el.props.value) === 'tok-1');
    const selects = elements(noReadPersonal.container).filter((el) => el.tag === 'select');
    const tokenSelect = selects.find((el) => el.options.some((o) => String(o.props.value) === 'tok-1'));
    assert.ok(tokenSelect, '应渲染绑定 API Key 的下拉框');
    assert.strictEqual(tokenSelect.selectedIndex, 0,
      '应默认选中第一个 API Key（verifyKey 初始化结果）');
    assert.ok(tokenSelect.options[0] && String(tokenSelect.options[0].props.value) === 'tok-1');
    assert.ok(noReadPersonal.calls.includes('GET /authz/key-bindings'),
      '应通过 key-bindings 初始化 keyScopes');
  });
  noReadPersonal.app.unmount();

  console.log('  ' + passed + ' passed');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});