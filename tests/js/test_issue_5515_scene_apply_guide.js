/*
 * Issue #5515：场景应用凭据/缺件向导 + 插件页按名深链。
 *
 * 覆盖：
 *   1. 纯函数 buildGuide：三段分组、同插件去重（缺凭据+未安装只归未安装并保留
 *      凭据次要提示）、空态 empty=true、坏数据容错。
 *   2. 接线：SceneMarket.vue 消费 credential_required/missing_plugins/cleared_plugins
 *      并弹 SceneApplyGuideDialog；无缺件保持原 toast + 跳转。
 *   3. 深链：app.js 透传 param → entries/plugins.js → PluginMarketView 按名搜索后
 *      打开详情抽屉，保留 PLUGINS_ENABLED 守卫与 hash 参数清理。
 *   4. i18n zh/en 词条齐备。
 *
 * 运行：node tests/js/test_issue_5515_scene_apply_guide.js
 */
const assert = require('assert')
const fs = require('fs')
const path = require('path')
const os = require('os')

const ROOT = path.resolve(__dirname, '../..')
const FE = path.join(ROOT, 'src/api/frontend')
const GUIDE = path.join(FE, 'app/src/views/scene-apply-guide.js')
const SCENE_MARKET = path.join(FE, 'app/src/views/SceneMarket.vue')
const DIALOG = path.join(FE, 'app/src/views/SceneApplyGuideDialog.vue')
const APP_JS = path.join(FE, 'shell/js/app.js')
const ENTRY = path.join(FE, 'app/src/views/entries/plugins.js')
const PLUGIN_VIEW = path.join(FE, 'app/src/views/PluginMarketView.vue')

let passed = 0
function check(name, fn) {
  fn()
  passed++
  console.log('  ✓ ' + name)
}
const read = (p) => fs.readFileSync(p, 'utf8')

;(async function main() {
  const tmp = path.join(os.tmpdir(), 'scene-apply-guide-' + process.pid + '.mjs')
  fs.writeFileSync(tmp, read(GUIDE))
  const mod = await import('file://' + tmp)
  fs.unlinkSync(tmp)
  const buildGuide = mod.buildGuide

  check('buildGuide: 三段分组 + 同插件去重', function () {
    const out = buildGuide({
      credential_required: [
        {
          plugin: 'both',
          display_name: 'Both',
          missing_fields: [{ key: 'ak', label: 'AK', required: true }],
          required_fields: ['ak'],
        },
        {
          plugin: 'cred-only',
          display_name: 'CredOnly',
          missing_fields: [{ key: 'token', label: 'Token', required: true }],
          required_fields: ['token'],
        },
      ],
      missing_plugins: [
        { name: 'both', display_name: 'Both', scope: 'node', market_id: 7, market_status: 'listed' },
        { name: 'both', display_name: 'BothDup', scope: 'agent', market_id: 7, market_status: 'listed' },
        { name: 'unlisted', display_name: 'Unlisted', scope: 'node', market_id: null, market_status: 'unknown' },
      ],
      cleared_plugins: [{ node_id: 'n1', plugin: 'personal-p', owner: 'u1' }],
    })
    assert.strictEqual(out.empty, false)
    assert.deepStrictEqual(out.missing.map((x) => x.name), ['both', 'unlisted'])
    assert.deepStrictEqual(out.credential.map((x) => x.plugin), ['cred-only'])
    assert.strictEqual(out.missing[0].credential.plugin, 'both', '同插件凭据作为次要提示')
    assert.strictEqual(out.missing[0].market_status, 'listed')
    assert.strictEqual(out.credential[0].required_fields[0], 'token')
    assert.deepStrictEqual(out.cleared.map((x) => x.name), ['personal-p'])
  })

  check('buildGuide: 空态 empty=true 且坏数据容错', function () {
    assert.strictEqual(buildGuide({}).empty, true)
    assert.strictEqual(buildGuide(null).empty, true)
    const bad = buildGuide({
      credential_required: [null, {}],
      missing_plugins: [null, { name: '  ' }],
      cleared_plugins: 'not-array',
    })
    assert.strictEqual(bad.empty, true)
    assert.deepStrictEqual(bad.credential, [])
    assert.deepStrictEqual(bad.missing, [])
    assert.deepStrictEqual(bad.cleared, [])
  })

  check('SceneMarket: apply 成功后消费三清单并弹引导，关闭走原跳转', function () {
    const src = read(SCENE_MARKET)
    assert.ok(/import \{ buildGuide \} from '\.\/scene-apply-guide'/.test(src), '应引入 buildGuide')
    assert.ok(/SceneApplyGuideDialog/.test(src), '应挂载引导弹窗组件')
    const i = src.indexOf('function consumeApplyGuide')
    assert.ok(i > 0, '应有 consumeApplyGuide')
    const seg = src.slice(i, i + 900)
    assert.ok(/credential_required/.test(seg), '应消费 credential_required')
    assert.ok(/missing_plugins/.test(seg), '应消费 missing_plugins')
    assert.ok(/cleared_plugins/.test(seg), '应消费 cleared_plugins')
    assert.ok(/guide\.empty/.test(seg), '无缺件走原流程')
    assert.ok(/applyGuideProceed/.test(src), '关闭弹窗后继续原跳转')
    assert.ok(/nav\('plugins', name\)/.test(src), '去配置/安装跳插件页深链')
  })

  check('引导弹窗: 三段 + 可关闭 + 未收录不给安装', function () {
    const src = read(DIALOG)
    assert.ok(/guide\.credential/.test(src), '缺凭据段')
    assert.ok(/guide\.missing/.test(src), '未安装段')
    assert.ok(/guide\.cleared/.test(src), '已清理段')
    assert.ok(/market_status === 'listed'/.test(src), '在售才给安装入口')
    assert.ok(/unknown_plugin/.test(src), '未收录文案')
    assert.ok(/@emit\('close'\)/.test(src) || /\$emit\('close'\)/.test(src), '可关闭不阻断')
  })

  check('app.js / entry: nav param 透传到 plugins 视图', function () {
    const app = read(APP_JS)
    assert.ok(/renderPlugins\(param\)/.test(app), 'app.js 应透传 param')
    assert.ok(/view === 'plugins' && !PLUGINS_ENABLED/.test(app), '保留 PLUGINS_ENABLED 守卫')
    const entry = read(ENTRY)
    assert.ok(/window\.renderPlugins = function \(param\)/.test(entry), 'entry 接收 param')
    assert.ok(/initialPluginName/.test(entry), 'entry 透传 initialPluginName')
    assert.ok(/if \(!pluginsEnabled\(\)\)/.test(entry), '保留开关守卫')
  })

  check('PluginMarketView: 按名搜索打开详情抽屉并清理 hash', function () {
    const src = read(PLUGIN_VIEW)
    assert.ok(/defineProps\(\{[\s\S]*initialPluginName/.test(src), '应接收 initialPluginName')
    assert.ok(/function openInitialPlugin/.test(src), '应有深链打开逻辑')
    const i = src.indexOf('function openInitialPlugin')
    const seg = src.slice(i, i + 1200)
    assert.ok(/\/plugins\/search\?q=/.test(seg), '走搜索契约精确定位')
    assert.ok(/openDetail\(/.test(seg), '命中后打开详情抽屉')
    assert.ok(/cleanDeepLinkHash/.test(seg), '打开后清理 hash 参数')
    assert.ok(/openInitialPlugin\(\)/.test(src), 'onMounted 消费深链')
  })

  check('i18n: zh/en 场景引导与深链词条齐备', function () {
    const zhSkills = JSON.parse(read(path.join(FE, 'shell/locales/zh/skills.json')))
    const enSkills = JSON.parse(read(path.join(FE, 'shell/locales/en/skills.json')))
    const zhGuide = zhSkills.scene_apply_guide || {}
    const enGuide = enSkills.scene_apply_guide || {}
    const keys = [
      'title', 'credential_title', 'credential_desc', 'credential_secondary',
      'missing_title', 'missing_desc', 'cleared_title', 'cleared_desc',
      'go_config', 'go_install', 'unknown_plugin', 'required_tag', 'later',
    ]
    keys.forEach(function (k) {
      assert.ok(zhGuide[k], 'zh skills 缺 scene_apply_guide.' + k)
      assert.ok(enGuide[k], 'en skills 缺 scene_apply_guide.' + k)
    })
    const zhPlugins = JSON.parse(read(path.join(FE, 'shell/locales/zh/plugins.json')))
    const enPlugins = JSON.parse(read(path.join(FE, 'shell/locales/en/plugins.json')))
    assert.ok(zhPlugins.deeplink_not_found, 'zh plugins 缺 deeplink_not_found')
    assert.ok(enPlugins.deeplink_not_found, 'en plugins 缺 deeplink_not_found')
  })

  console.log('\n#5515 场景应用引导契约通过 (' + passed + '/7)')
})().catch(function (e) {
  console.error(e)
  process.exit(1)
})