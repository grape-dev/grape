const assert = require('assert')
const fs = require('fs')
const path = require('path')
const { pathToFileURL } = require('url')

const ROOT = path.resolve(__dirname, '../..')
const APP = path.join(ROOT, 'src/api/frontend/app/src')
const LOCALES = path.join(ROOT, 'src/api/frontend/shell/locales')
const NAMING_JS = path.join(APP, 'lib/naming-presets.js')
const DASH = fs.readFileSync(path.join(APP, 'views/DashboardView.vue'), 'utf8')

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

  check('R4 场景详情页命名包控件 + 逐节点编辑器 + 保存链路', function () {
    assert.ok(/from '\.\.\/lib\/naming-presets\.js'/.test(DASH), '应引入命名预设模块')
    assert.ok(/class="dbv-namingbar"/.test(DASH), '详情页应有命名包控件')
    assert.ok(/v-model="namingPresetId"/.test(DASH), '应有预设下拉')
    assert.ok(/applySceneNaming\(namingPresetId\)/.test(DASH), '应有套用按钮')
    assert.ok(/restoreDefaultNaming\(\)/.test(DASH), '应有恢复默认按钮')
    assert.ok(/v-model="node\.display_name"/.test(DASH), '节点编辑应可改 display_name')
    assert.ok(/v-model="node\.duty"/.test(DASH), '节点编辑应可改 duty')
    assert.ok(/maxlength="50"/.test(DASH) && /maxlength="200"/.test(DASH), '输入应有长度约束')
    assert.ok(/nodeDisplayName\(node\)/.test(DASH) && /nodeDuty\(node\)/.test(DASH), '渲染应走优先级解析')
    const payloadSeg = DASH.slice(DASH.indexOf('function buildNodesPayload('),
      DASH.indexOf('function buildNodesPayload(') + 1600)
    assert.ok(/display_name/.test(payloadSeg) && /duty/.test(payloadSeg), '保存负载应携带命名字段')
    const saveSeg = DASH.slice(DASH.indexOf('function saveSceneEdit('),
      DASH.indexOf('function saveSceneEdit(') + 1800)
    assert.ok(/naming: namingMeta/.test(saveSeg), '保存场景应透传 naming')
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
