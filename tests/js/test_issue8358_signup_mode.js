const assert = require('assert')
const path = require('path')
const { pathToFileURL } = require('url')

const ROOT = path.resolve(__dirname, '..', '..')
const MOD = path.join(ROOT, 'src/api/frontend/app/src/lib/signup-mode.js')

async function run() {
  const { normalizeSignupMode, signupNoticeKeys, reconcileSignupMode, applySignupModeAttribute } = await import(pathToFileURL(MOD).href)
  assert.strictEqual(normalizeSignupMode('open'), 'open')
  assert.strictEqual(normalizeSignupMode('whitelist'), 'whitelist')
  assert.strictEqual(normalizeSignupMode('closed'), 'closed')
  assert.strictEqual(normalizeSignupMode('unknown'), 'unknown')
  assert.strictEqual(normalizeSignupMode(undefined), 'unknown')
  assert.strictEqual(normalizeSignupMode('legacy'), 'unknown')

  const root = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v } }
  applySignupModeAttribute('closed', root)
  assert.strictEqual(root.attrs['data-signup-mode'], 'closed')
  applySignupModeAttribute('legacy', root)
  assert.strictEqual(root.attrs['data-signup-mode'], 'unknown')
  applySignupModeAttribute('open', root)
  assert.strictEqual(root.attrs['data-signup-mode'], 'open')

  assert.deepStrictEqual(signupNoticeKeys('closed'), { titleKey: 'app.login.signup_closed_title', key: 'app.login.signup_closed_hint' })
  assert.deepStrictEqual(signupNoticeKeys('unknown'), { titleKey: 'app.login.signup_closed_title', key: 'app.login.signup_closed_hint' })
  assert.deepStrictEqual(signupNoticeKeys('whitelist'), { titleKey: 'app.login.signup_whitelist_title', key: 'app.login.signup_whitelist_hint' })
  assert.deepStrictEqual(signupNoticeKeys('open'), { titleKey: '', key: '' })
  assert.deepStrictEqual(signupNoticeKeys('whitelist', false), { titleKey: '', key: '' })

  let providerCalls = 0
  let modeCalls = 0
  let applied = null
  const api = {
    get(url) {
      assert.strictEqual(url, '/auth/providers')
      return Promise.resolve({ signup_mode: 'closed', providers: [{ provider: 'gitcode' }] })
    },
  }
  reconcileSignupMode(api, (mode) => { applied = mode }, (providers) => {
    providerCalls += 1
    assert.strictEqual(providers.length, 1)
  })
  await Promise.resolve()
  await Promise.resolve()
  assert.strictEqual(providerCalls, 1)
  assert.strictEqual(applied, 'closed')
  assert.strictEqual(modeCalls, 0)

  reconcileSignupMode(null, () => { providerCalls += 1 })
  reconcileSignupMode({ get: () => Promise.reject(new Error('network')) }, () => { modeCalls += 1 })
  await Promise.resolve()
  await Promise.resolve()
  assert.strictEqual(providerCalls, 1)

  console.log('PASS tests/js/test_issue8358_signup_mode.js')
}

run().catch((e) => {
  console.error(e)
  process.exit(1)
})
