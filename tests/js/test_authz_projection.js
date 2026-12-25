/*
 * 页面权限投影（authzProjection.js）：三态收敛、fail-closed、缓存键 scope 隔离。
 * 只断言纯函数；真实 effective 与页面接线由 AC 手工/接口断言覆盖。
 */
const assert = require('assert');
const path = require('path');
const { pathToFileURL } = require('url');

(async () => {
  const mod = await import(
    pathToFileURL(
      path.resolve(__dirname, '../../src/api/frontend/app/src/lib/authzProjection.js'),
    ).href
  );
  let passed = 0;
  async function check(name, fn) {
    await fn();
    passed++;
    console.log('  ✓ ' + name);
  }

  await check('allow=true 才可见', () => {
    assert.strictEqual(mod.projectEffective({ allow: true }), mod.VISIBLE);
    assert.strictEqual(mod.isOperable(mod.VISIBLE), true);
    assert.strictEqual(mod.isOperable(mod.DISABLED), false);
  });

  await check('显式 deny 默认隐藏，可按调用点降级为 disabled', () => {
    assert.strictEqual(mod.projectEffective({ allow: false }), mod.HIDDEN);
    assert.strictEqual(
      mod.projectEffective({ allow: false }, { denied: mod.DISABLED }),
      mod.DISABLED,
    );
    assert.strictEqual(mod.isHidden(mod.HIDDEN), true);
    assert.strictEqual(mod.isHidden(mod.DISABLED), false);
  });

  await check('缺结果 / 加载中 / 请求失败一律隐藏（fail-closed）', () => {
    assert.strictEqual(mod.projectEffective(null), mod.HIDDEN);
    assert.strictEqual(mod.projectEffective(undefined), mod.HIDDEN);
    assert.strictEqual(mod.projectEffective({}), mod.HIDDEN);
    assert.strictEqual(mod.projectEffective({ loading: true }), mod.HIDDEN);
    assert.strictEqual(mod.projectEffective({ allow: false, error: new Error('503') }), mod.HIDDEN);
    assert.strictEqual(
      mod.projectEffective({ allow: false, error: new Error('timeout') }, { denied: mod.DISABLED }),
      mod.HIDDEN,
    );
    assert.strictEqual(mod.projectEffective({ allow: true, error: new Error('x') }), mod.HIDDEN);
  });

  await check('缓存键区分 subject / capability / scope', () => {
    const base = mod.projectionKey('grape:1', 'org.member.read', 'org:A');
    assert.strictEqual(base, mod.projectionKey('grape:1', 'org.member.read', 'org:A'));
    assert.notStrictEqual(base, mod.projectionKey('grape:2', 'org.member.read', 'org:A'));
    assert.notStrictEqual(base, mod.projectionKey('grape:1', 'org.member.grant', 'org:A'));
    assert.notStrictEqual(base, mod.projectionKey('grape:1', 'org.member.read', 'org:B'));
  });

  await check('effective 查询携带并编码 subject / capability / scope', () => {
    const q = mod.effectiveQuery({
      subject: 'grape:1',
      capability: 'org.member.grant',
      scope: 'org:A/repo:R',
    });
    assert.ok(q.includes('subject=grape%3A1'));
    assert.ok(q.includes('capability=org.member.grant'));
    assert.ok(q.includes('scope=org%3AA%2Frepo%3AR'));
    assert.ok(!q.includes('credential_kind='));
    assert.ok(
      mod.effectiveQuery({ subject: 'key:1', capability: 'c', scope: 's', credentialKind: 'key' })
        .includes('credential_kind=key'),
    );
  });

  await check('fetchEffective 归一化判定，失败不抛出', async () => {
    const allow = await mod.fetchEffective(async () => ({
      allow: true,
      reason: 'ALLOW',
      reason_zh: '允许',
      matched: 'role:owner',
    }), { subject: 'grape:1', capability: 'org.member.read', scope: 'org:A' });
    assert.strictEqual(allow.allow, true);
    assert.strictEqual(allow.reasonZh, '允许');
    assert.strictEqual(mod.projectEffective(allow), mod.VISIBLE);

    const deny = await mod.fetchEffective(async () => ({ allow: false, reason: 'NO_BINDING' }), {
      subject: 'grape:1',
      capability: 'org.role.grant',
      scope: 'org:A',
    });
    assert.strictEqual(deny.allow, false);
    assert.strictEqual(mod.projectEffective(deny), mod.HIDDEN);

    const down = await mod.fetchEffective(async () => {
      throw new Error('503')
    }, { subject: 'grape:1', capability: 'org.member.read', scope: 'org:A' });
    assert.ok(down.error instanceof Error);
    assert.strictEqual(mod.projectEffective(down, { denied: mod.DISABLED }), mod.HIDDEN);
  });

  console.log(`  ${passed} checks passed`);
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});