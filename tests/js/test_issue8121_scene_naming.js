const assert = require('assert')
const fs = require('fs')
const path = require('path')
const { pathToFileURL } = require('url')

const ROOT = path.resolve(__dirname, '../..')
const APP = path.join(ROOT, 'src/api/frontend/app/src')
const LOCALES = path.join(ROOT, 'src/api/frontend/shell/locales')
const NAMING_JS = path.join(APP, 'lib/naming-presets.js')

let passed = 0
function check(name, fn) {
  fn()
  passed++
  console.log('  ✓ ' + name)
}

function loadPack(lang) {
  return {
    agents: JSON.parse(fs.readFileSync(path.join(LOCALES, lang, 'agents.json'), 'utf8')),
    dashboard: JSON.parse(fs.readFileSync(path.join(LOCALES, lang, 'dashboard.json'), 'utf8')),
  }
}

function translatorFor(pack, skipPrefixes) {
  return function (key) {
    if (skipPrefixes && skipPrefixes.some((x) => key.startsWith(x))) return key
    const parts = String(key || '').split('.')
    let cur = pack
    for (let i = 0; i < parts.length; i++) {
      if (!cur || typeof cur !== 'object') return key
      cur = cur[parts[i]]
    }
    return typeof cur === 'string' ? cur : key
  }
}

async function main() {
  const naming = await import(pathToFileURL(NAMING_JS).href)
  const zh = loadPack('zh')
  const en = loadPack('en')
  const tZh = translatorFor(zh)
  const tEn = translatorFor(en)

  check('R1 预设包至少包含默认包与视频制作包', function () {
    const ids = naming.NAMING_PRESETS.map((p) => p.id)
    assert.ok(ids.includes('default') && ids.includes('video'), '应有 default/video 预设')
    assert.ok(naming.NAMING_PRESETS.length >= 2)
    assert.strictEqual(naming.getNamingPreset('video').id, 'video')
    assert.strictEqual(naming.getNamingPreset('unknown').id, 'default')
    assert.ok(tZh(naming.getNamingPreset('video').labelKey))
  })

  check('R2 视频制作包按角色映射展示名与职责，默认包清空命名', function () {
    const nodes = ['vod', 'issue', 'coding', 'qa', 'sre'].map((id) => ({
      id,
      tag: id,
      display_name: '旧名',
      duty: '旧职责',
    }))
    const videoNodes = naming.applyNamingPreset(nodes, 'video', tZh)
    assert.deepStrictEqual(
      videoNodes.map((n) => n.display_name),
      ['编排', '写稿', '制作', '剪辑', '发布']
    )
    videoNodes.forEach((n) => assert.ok(n.duty && n.duty !== '旧职责'))
    const enNodes = naming.applyNamingPreset(nodes, 'video', tEn)
    assert.deepStrictEqual(
      enNodes.map((n) => n.display_name),
      ['Orchestrate', 'Script', 'Produce', 'Edit', 'Publish']
    )
    const defaultNodes = naming.applyNamingPreset(videoNodes, 'default', tZh)
    defaultNodes.forEach((n) => {
      assert.ok(!Object.prototype.hasOwnProperty.call(n, 'display_name'))
      assert.ok(!Object.prototype.hasOwnProperty.call(n, 'duty'))
    })
    assert.strictEqual(nodes[0].display_name, '旧名')
  })

  check('R3 展示名/职责优先级 display_name > role.* > type.* > 兜底', function () {
    const stub = function (key) {
      const map = {
        'agents.role.aligner.name': 'ROLE_NAME',
        'agents.role.aligner.desc': 'ROLE_DESC',
        'agents.type.vod.name': 'TYPE_NAME',
        'agents.type.vod.desc': 'TYPE_DESC',
        'agents.type.aligner.name': 'ALIGNER_NAME',
        'agents.type.aligner.desc': 'ALIGNER_DESC',
      }
      return map[key] || key
    }
    const custom = { id: 'vod', tag: 'vod', display_name: '自定义名', duty: '自定义职责' }
    assert.strictEqual(naming.resolveNodeDisplayName(custom, stub, 'FALLBACK'), '自定义名')
    assert.strictEqual(naming.resolveNodeDuty(custom, stub, 'FALLBACK'), '自定义职责')
    const plain = { id: 'vod', tag: 'vod' }
    assert.strictEqual(naming.resolveNodeDisplayName(plain, stub, 'FALLBACK'), 'ROLE_NAME')
    assert.strictEqual(naming.resolveNodeDuty(plain, stub, 'FALLBACK'), 'ROLE_DESC')
    const noRole = function (key) {
      if (key.startsWith('agents.role.')) return key
      return stub(key)
    }
    assert.strictEqual(naming.resolveNodeDisplayName(plain, noRole, 'FALLBACK'), 'TYPE_NAME')
    assert.strictEqual(naming.resolveNodeDuty(plain, noRole, 'FALLBACK'), 'TYPE_DESC')
    const noLocale = function (key) {
      return key
    }
    assert.strictEqual(naming.resolveNodeDisplayName(plain, noLocale, 'FALLBACK'), 'FALLBACK')
    assert.strictEqual(naming.resolveNodeDuty(plain, noLocale, 'FALLBACK'), 'FALLBACK')
  })

  check('R4 命名包套用/恢复默认行为与元数据构造', function () {
    const videoAction = naming.resolveNamingPresetAction('video', false)
    assert.deepStrictEqual(videoAction, { presetId: 'video', meta: { preset: 'video' } })
    const nodes = [{ id: 'vod', tag: 'vod', display_name: '旧名', duty: '旧职责' }]
    const applied = naming.applyNamingPreset(nodes, videoAction.presetId, tZh)
    assert.strictEqual(applied[0].display_name, '编排')
    assert.ok(applied[0].duty && applied[0].duty !== '旧职责')

    const restoreAction = naming.resolveNamingPresetAction('video', true)
    assert.deepStrictEqual(restoreAction, { presetId: 'default', meta: {} })
    const cleared = naming.applyNamingPreset(applied, restoreAction.presetId, tZh)
    assert.ok(!Object.prototype.hasOwnProperty.call(cleared[0], 'display_name'))
    assert.ok(!Object.prototype.hasOwnProperty.call(cleared[0], 'duty'))

    const fallbackAction = naming.resolveNamingPresetAction('unknown', false)
    assert.deepStrictEqual(fallbackAction, { presetId: 'default', meta: { preset: 'default' } })
  })

  check('R4b 兜底文案惰性求值只在无自定义与本地化时调用', function () {
    let calls = 0
    const fallback = function () {
      calls++
      return 'FALLBACK'
    }
    const custom = { id: 'vod', tag: 'vod', display_name: '自定义名', duty: '自定义职责' }
    assert.strictEqual(naming.resolveNodeDisplayName(custom, tZh, fallback), '自定义名')
    assert.strictEqual(naming.resolveNodeDuty(custom, tZh, fallback), '自定义职责')
    assert.strictEqual(calls, 0)

    const localized = { id: 'vod', tag: 'vod' }
    assert.ok(naming.resolveNodeDisplayName(localized, tZh, fallback))
    assert.ok(naming.resolveNodeDuty(localized, tZh, fallback))
    assert.strictEqual(calls, 0)

    const noLocale = function (key) {
      return key
    }
    assert.strictEqual(naming.resolveNodeDisplayName(localized, noLocale, fallback), 'FALLBACK')
    assert.strictEqual(naming.resolveNodeDuty(localized, noLocale, fallback), 'FALLBACK')
    assert.strictEqual(calls, 2)
  })

  check('R5 命名包词条 zh/en 双包齐备', function () {
    const keys = [
      'naming_title', 'naming_preset_default', 'naming_preset_video', 'naming_apply',
      'naming_restore_default', 'naming_display_name', 'naming_duty',
      'naming_video_aligner_name', 'naming_video_aligner_duty',
      'naming_video_planner_name', 'naming_video_planner_duty',
      'naming_video_generator_name', 'naming_video_generator_duty',
      'naming_video_validator_name', 'naming_video_validator_duty',
      'naming_video_releaser_name', 'naming_video_releaser_duty',
    ]
    keys.forEach((k) => {
      assert.ok(zh.dashboard[k], 'zh dashboard 缺 ' + k)
      assert.ok(en.dashboard[k], 'en dashboard 缺 ' + k)
    })
  })

  console.log('\n#8121 场景命名包前端契约通过 (' + passed + '/' + passed + ')')
}

main().catch(function (e) {
  console.error(e && e.stack ? e.stack : e)
  process.exit(1)
})
