const assert = require('assert')
const fs = require('fs')
const path = require('path')
const { pathToFileURL } = require('url')

const ROOT = path.resolve(__dirname, '../..')
const APP = path.join(ROOT, 'src/api/frontend/app/src')
const LOCALES = path.join(ROOT, 'src/api/frontend/shell/locales')
const ROLES_JS = path.join(APP, 'lib/roles.js')
const STAGE_META = path.join(APP, 'lib/stage-meta.js')

let passed = 0
function check(name, fn) {
  fn()
  passed++
  console.log('  ✓ ' + name)
}

function parsePyAliases(py) {
  const roleLine = py.match(
    /ROLE_ALIGNER,\s*ROLE_PLANNER,\s*ROLE_GENERATOR,\s*ROLE_VALIDATOR,\s*ROLE_RELEASER\s*=\s*\(([^)]+)\)/
  )
  assert.ok(roleLine, '未解析到 ROLE_* 常量')
  const roleConsts = {}
  const names = ['ALIGNER', 'PLANNER', 'GENERATOR', 'VALIDATOR', 'RELEASER']
  const values = roleLine[1].match(/"([^"]+)"/g).map((s) => s.slice(1, -1))
  assert.strictEqual(values.length, 5, 'ROLE_* 常量数量应为 5')
  names.forEach((n, i) => {
    roleConsts['ROLE_' + n] = values[i]
  })
  const mapBlock = (name) => {
    const m = py.match(new RegExp(name + '\\s*=\\s*\\{([\\s\\S]*?)\\}'))
    assert.ok(m, '未解析到 ' + name)
    return m[1]
  }
  const pairs = (block) => {
    const out = {}
    const re = /(ROLE_[A-Z_]+|"[^"]+"|'[^']+')\s*:\s*("[^"]+"|'[^']+')/g
    let m
    while ((m = re.exec(block))) {
      const rawKey = m[1]
      const key = rawKey.startsWith('ROLE_') ? roleConsts[rawKey] : rawKey.slice(1, -1)
      out[key] = m[2].slice(1, -1)
    }
    return out
  }
  return {
    roleToLegacy: pairs(mapBlock('_LEGACY_ROLES')),
    aliases: pairs(mapBlock('_ROLE_ALIASES')),
  }
}

function loadLocale(lang, mod) {
  return JSON.parse(fs.readFileSync(path.join(LOCALES, lang, mod + '.json'), 'utf8'))
}

function translatorFor(pack, missingRoleKeys) {
  return function (key) {
    if (missingRoleKeys && missingRoleKeys.some((x) => key.startsWith(x))) return key
    const parts = key.replace(/^agents\./, '').split('.')
    let cur = pack
    for (let i = 0; i < parts.length; i++) {
      if (!cur || typeof cur !== 'object') return key
      cur = cur[parts[i]]
    }
    return typeof cur === 'string' ? cur : key
  }
}

async function main() {
  const roles = await import(pathToFileURL(ROLES_JS).href)
  const stage = await import(pathToFileURL(STAGE_META).href)
  const py = fs.readFileSync(path.join(ROOT, 'src/kernel/agent_roles.py'), 'utf8')
  const pyMaps = parsePyAliases(py)

  check('R1 roles.js 与后端 agent_roles.py 双射及别名一致', function () {
    assert.deepStrictEqual(roles.ROLES, ['aligner', 'planner', 'generator', 'validator', 'releaser'])
    assert.deepStrictEqual(roles.ROLE_TO_LEGACY, pyMaps.roleToLegacy)
    const inverse = {}
    Object.keys(pyMaps.roleToLegacy).forEach((k) => {
      inverse[pyMaps.roleToLegacy[k]] = k
    })
    assert.deepStrictEqual(roles.LEGACY_TO_ROLE, inverse)
    assert.deepStrictEqual(roles.ROLE_ALIASES, pyMaps.aliases)
    assert.strictEqual(roles.toRole('vod'), 'aligner')
    assert.strictEqual(roles.toRole('coding'), 'generator')
    assert.strictEqual(roles.toRole('sync'), 'aligner')
    assert.strictEqual(roles.toRole('unknown'), 'unknown')
    assert.strictEqual(roles.toRole(5), 5)
    assert.strictEqual(roles.toLegacy('aligner'), 'vod')
    assert.strictEqual(roles.toLegacy('vod'), 'vod')
    assert.strictEqual(roles.toLegacy('deploy'), 'sre')
    assert.strictEqual(roles.toLegacy(null), null)
    assert.strictEqual(roles.toRole('constructor'), 'constructor')
    assert.strictEqual(roles.toRole('toString'), 'toString')
    assert.strictEqual(roles.toRole('__proto__'), '__proto__')
    assert.strictEqual(roles.toLegacy('constructor'), 'constructor')
  })

  check('R2 展示视图角色比较无旧字面量裸比较残留', function () {
    function sourceFiles(dir) {
      const out = []
      fs.readdirSync(dir, { withFileTypes: true }).forEach((entry) => {
        const full = path.join(dir, entry.name)
        if (entry.isDirectory()) out.push(...sourceFiles(full))
        else if (/\.(js|vue)$/.test(entry.name)) out.push(full)
      })
      return out
    }
    const files = sourceFiles(APP)
    const oldRole = '(?:vod|issue|coding|qa|sre)'
    const roleWord = '(?:stage|tag|id|agent|role|node)'
    const patterns = [
      new RegExp(roleWord + '[^\\n]*?(?:===|!==)\\s*[\'"]' + oldRole + '[\'"]', 'i'),
      new RegExp('[\'"]' + oldRole + '[\'"]\\s*(?:===|!==)[^\\n]*?' + roleWord, 'i'),
      new RegExp('\\.(?:includes|indexOf)\\(\\s*[\'"]' + oldRole + '[\'"]'),
      new RegExp('\\[[^\\]]*[\'"]' + oldRole + '[\'"][^\\]]*\\]\\s*\\.(?:includes|indexOf)\\('),
    ]
    const hits = []
    files.forEach((file) => {
      fs.readFileSync(file, 'utf8')
        .split('\n')
        .forEach((line, idx) => {
          if (line.includes('nav_scope')) return
          if (patterns.some((re) => re.test(line))) {
            hits.push(path.relative(ROOT, file) + ':' + (idx + 1) + ' ' + line.trim())
          }
        })
    })
    assert.deepStrictEqual(hits, [], '旧角色字面量裸比较残留: ' + hits.join('; '))
  })

  check('R3 旧值 stage/agent_type 经 stage-meta 归一仍正确展示', function () {
    assert.deepStrictEqual(stage.STAGE_ORDER, roles.ROLES)
    assert.deepStrictEqual(Object.keys(stage.TAG_COLORS).filter((k) => k !== 'chat'), roles.ROLES)
    assert.deepStrictEqual(Object.keys(stage.TAG_CLASSES).filter((k) => k !== 'chat'), roles.ROLES)
    assert.deepStrictEqual(Object.keys(stage.STAGE_I18N_KEYS).filter((k) => k !== 'done'), roles.ROLES)
    assert.deepStrictEqual(Object.keys(stage.STAGE_LABELS).filter((k) => k !== 'done'), roles.ROLES)
    const pairs = [
      ['vod', 'aligner'],
      ['issue', 'planner'],
      ['coding', 'generator'],
      ['qa', 'validator'],
      ['sre', 'releaser'],
    ]
    pairs.forEach(([legacy, role]) => {
      assert.strictEqual(stage.normalizeStage(legacy), role)
      assert.strictEqual(stage.normalizeStage(role), role)
      assert.strictEqual(stage.stageColor(legacy), stage.stageColor(role))
      assert.strictEqual(stage.stageClass(legacy), stage.stageClass(role))
      assert.ok(stage.stageColor(legacy))
      assert.ok(stage.stageClass(legacy))
    })
    assert.strictEqual(stage.normalizeStage('Coding'), 'generator')
    assert.strictEqual(stage.normalizeStage('unknown'), '')
    assert.strictEqual(stage.stageLabel('vod', (k) => k), 'VOD')
    assert.strictEqual(stage.stageLabel('coding', (k) => k), 'Coding')
    assert.strictEqual(stage.stageLabel('generator', (k) => k), 'Coding')
    assert.strictEqual(stage.stageLabel('coding', (k) => k === 'pipeline.agent_coding' ? '编码' : k), '编码')
    const nodes = [{ id: 'vod' }, { tag: 'Coding' }, { tag: 'qa' }]
    assert.strictEqual(stage.stageIndexOf(nodes, 'coding'), 1)
    assert.strictEqual(stage.stageIndexOf(nodes, 'generator'), 1)
    assert.strictEqual(stage.stageIndexOf(nodes, 'sre'), -1)
    assert.strictEqual(stage.nodeTag({ tag: 'vod' }), 'aligner')
    assert.strictEqual(stage.nodeTag({ id: 'Coding' }), 'generator')
    assert.strictEqual(stage.stageColor('constructor'), '')
    assert.strictEqual(stage.stageClass('constructor'), '')
    assert.strictEqual(stage.stageLabel('constructor', (k) => k), 'constructor')
  })

  check('R4 locale role.* 优先、type.* 回退，zh/en 双语一致', function () {
    ;['zh', 'en'].forEach((lang) => {
      const pack = loadLocale(lang, 'agents')
      roles.ROLES.forEach((role) => {
        const legacy = roles.toLegacy(role)
        assert.ok(pack.role[role] && pack.role[role].name && pack.role[role].desc, lang + ' 缺 role.' + role)
        assert.ok(pack.type[legacy] && pack.type[legacy].name && pack.type[legacy].desc, lang + ' 缺 type.' + legacy)
      })
      const t = translatorFor(pack)
      assert.strictEqual(roles.agentText(t, 'vod', 'name'), pack.role.aligner.name)
      assert.strictEqual(roles.agentText(t, 'aligner', 'desc'), pack.role.aligner.desc)
      assert.notStrictEqual(pack.role.aligner.desc, pack.type.vod.desc)
      const tFallback = translatorFor(pack, ['agents.role.aligner'])
      assert.strictEqual(roles.agentText(tFallback, 'vod', 'name'), pack.type.vod.name)
      assert.strictEqual(roles.agentText(tFallback, 'vod', 'desc'), pack.type.vod.desc)
      const base = translatorFor(pack, ['agents.role.', 'agents.type.vod'])
      const tFallbackRole = function (key) {
        if (key === 'agents.type.aligner.name') return 'Aligner Agent'
        return base(key)
      }
      assert.strictEqual(roles.agentText(tFallbackRole, 'vod', 'name'), 'Aligner Agent')
      assert.strictEqual(roles.agentText(t, 'missing', 'name', 'Fallback'), 'Fallback')
    })
  })

  console.log('\n#8094 全部通过 (' + passed + '/' + passed + ')')
}

main().catch(function (e) {
  console.error(e && e.stack ? e.stack : e)
  process.exit(1)
})
