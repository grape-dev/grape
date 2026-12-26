'use strict'
const assert = require('assert')
const path = require('path')
const { pathToFileURL } = require('url')

async function run() {
  const modUrl = pathToFileURL(
    path.resolve(__dirname, '../../src/api/frontend/app/src/lib/skillPicker.js')
  ).href
  const {
    normalizedSkillScope,
    buildSkillPickerView,
    skillPreviewCacheKey,
    createSkillPreviewCache,
    createSkillPreviewLoader,
    resolvePreviewErrorKey,
    renderSkillPreviewHtml,
  } = await import(modUrl)

  // 1. Scope normalization defaults empty/missing scope to 'official'
  assert.strictEqual(normalizedSkillScope({}), 'official')
  assert.strictEqual(normalizedSkillScope({ scope: '' }), 'official')
  assert.strictEqual(normalizedSkillScope({ scope: '  repo  ' }), 'repo')
  assert.strictEqual(normalizedSkillScope({ scope: 'user' }), 'user')

  // 2. Single-pass filtering, tab counts, filteredCount, and groups
  const sample = [
    { skill_id: 1, skill_name: 'vod-cli', display_name: 'VOD CLI', scope: '', description: 'cli tool' },
    { skill_id: 2, skill_name: 'vod-repo', display_name: 'VOD Repo', scope: 'repo', description: 'repo custom' },
    { skill_id: 3, skill_name: 'vod-user', display_name: 'VOD User', scope: 'user', description: 'personal draft' },
    { skill_id: 4, skill_name: 'qa-check', display_name: 'QA Check', scope: 'official', description: 'verify' },
  ]
  const allView = buildSkillPickerView(sample, 'vod', 'all')
  assert.deepStrictEqual(allView.counts, { all: 3, official: 1, repo: 1, user: 1 })
  assert.strictEqual(allView.filteredCount, 3)
  assert.deepStrictEqual(
    allView.groups.map((g) => g.key),
    ['official', 'repo', 'user']
  )

  const repoOnly = buildSkillPickerView(sample, 'vod', 'repo')
  assert.deepStrictEqual(repoOnly.counts, { all: 3, official: 1, repo: 1, user: 1 })
  assert.strictEqual(repoOnly.filteredCount, 1)
  assert.strictEqual(repoOnly.groups.length, 1)
  assert.strictEqual(repoOnly.groups[0].items[0].skill_id, 2)

  // 3. Cache key includes repo context to avoid cross-repo stale preview
  assert.strictEqual(skillPreviewCacheKey({ skill_id: 10 }, 'org/repo-a'), 'org/repo-a:10')
  assert.strictEqual(skillPreviewCacheKey({ skill_id: 10 }, 'org/repo-b'), 'org/repo-b:10')
  assert.strictEqual(skillPreviewCacheKey({}, 'org/repo-a'), '')

  // 4. Bounded preview cache evicts oldest entry and supports explicit clear()
  const cache = createSkillPreviewCache(2)
  cache.set('r:1', { content: 'a' })
  cache.set('r:2', { content: 'b' })
  assert.deepStrictEqual(cache.get('r:1'), { content: 'a' })
  cache.set('r:3', { content: 'c' })
  assert.strictEqual(cache.size(), 2)
  assert.strictEqual(cache.get('r:2'), undefined)
  assert.deepStrictEqual(cache.get('r:1'), { content: 'a' })
  assert.deepStrictEqual(cache.get('r:3'), { content: 'c' })
  cache.clear()
  assert.strictEqual(cache.size(), 0)

  // 5. 503 fallback maps to dedicated OBS-unavailable i18n key
  assert.strictEqual(resolvePreviewErrorKey({ status: 503 }), 'dv2.skill_preview_error_obs')
  assert.strictEqual(
    resolvePreviewErrorKey({ response: { status: 503 } }),
    'dv2.skill_preview_error_obs'
  )
  assert.strictEqual(resolvePreviewErrorKey({ status: 500 }), 'dv2.skill_preview_error')
  assert.strictEqual(resolvePreviewErrorKey(new Error('network')), 'dv2.skill_preview_error')

  // 6. Real createSkillPreviewLoader discards stale slow responses, caches hits, resets, and handles 503
  let calls = 0
  let lastState = null
  const resolvers = {}
  const loader = createSkillPreviewLoader({
    cache: createSkillPreviewCache(2),
    fetchDetail(skill) {
      calls += 1
      return new Promise((resolve, reject) => {
        resolvers[skill.skill_id] = { resolve, reject }
      })
    },
  })

  const pSlow = loader.load({ skill_id: 101 }, 'org/a', {
    onState: (st) => {
      lastState = st
    },
  })
  const pFast = loader.load({ skill_id: 102 }, 'org/a', {
    onState: (st) => {
      lastState = st
    },
  })
  resolvers[102].resolve({ content: 'fast-content' })
  const rFast = await pFast
  resolvers[101].resolve({ content: 'slow-stale-content' })
  const rSlow = await pSlow

  assert.strictEqual(rFast.applied, true)
  assert.strictEqual(rFast.source, 'network')
  assert.strictEqual(rSlow.applied, false)
  assert.strictEqual(rSlow.source, 'stale')
  assert.deepStrictEqual(lastState, {
    loading: false,
    detail: { content: 'fast-content' },
    errorKey: '',
  })

  // Cache hit does not invoke fetchDetail again
  const callsBeforeHit = calls
  const rHit = await loader.load({ skill_id: 102 }, 'org/a', {
    onState: (st) => {
      lastState = st
    },
  })
  assert.strictEqual(rHit.source, 'cache')
  assert.strictEqual(calls, callsBeforeHit)

  // Reset invalidates in-flight request and clears cache
  const pInflight = loader.load({ skill_id: 103 }, 'org/a', {
    onState: (st) => {
      lastState = st
    },
  })
  loader.reset()
  resolvers[103].resolve({ content: 'after-close' })
  const rInflight = await pInflight
  assert.strictEqual(rInflight.applied, false)
  assert.strictEqual(rInflight.source, 'stale')

  // 503 error maps to dedicated OBS-unavailable i18n key
  const pErr = loader.load({ skill_id: 104 }, 'org/a', {
    onState: (st) => {
      lastState = st
    },
  })
  resolvers[104].reject({ status: 503 })
  const rErr = await pErr
  assert.strictEqual(rErr.applied, true)
  assert.strictEqual(rErr.source, 'error')
  assert.strictEqual(rErr.errorKey, 'dv2.skill_preview_error_obs')
  assert.deepStrictEqual(lastState, {
    loading: false,
    detail: null,
    errorKey: 'dv2.skill_preview_error_obs',
  })

  // 7. SKILL.md preview strips BOM, escapes YAML frontmatter, delegates body, and falls back safely
  const rawSkill =
    '\uFEFF---\nname: demo-skill\ndescription: <script>alert(1)</script>\n---\n\n# Heading\nBody'
  const rendered = renderSkillPreviewHtml(rawSkill, (body) => '<article>' + body.trim() + '</article>')
  assert.ok(rendered.includes('<table class="skm-pv-fm">'))
  assert.ok(rendered.includes('&lt;script&gt;alert(1)&lt;/script&gt;'))
  assert.ok(!rendered.includes('<script>'))
  assert.ok(rendered.includes('<article># Heading\nBody</article>'))

  const fallbackRendered = renderSkillPreviewHtml('<b>raw</b>', null)
  assert.strictEqual(fallbackRendered, '<pre class="skm-pv-md-raw">&lt;b&gt;raw&lt;/b&gt;</pre>')
  assert.strictEqual(renderSkillPreviewHtml('', () => '<p>x</p>'), '')

  // 8. YAML frontmatter edge cases: inline comments, nested mappings, block scalar '#' lines
  const edgeSkill = [
    '---',
    'name: demo-skill  # inline note',
    'label: "keep # inside quotes"',
    'meta:',
    '  owner: team-a',
    '  tier: p0',
    'tags:',
    '  - alpha',
    '  - beta  # tag note',
    'notes: |',
    '  line 1',
    '  # literal heading inside block',
    '---',
    'Body text',
  ].join('\n')
  const edgeHtml = renderSkillPreviewHtml(edgeSkill, (body) => '<p>' + body.trim() + '</p>')
  assert.ok(edgeHtml.includes('<tr><th>name</th><td>demo-skill</td></tr>'))
  assert.ok(!edgeHtml.includes('inline note'))
  assert.ok(edgeHtml.includes('<tr><th>label</th><td>&quot;keep # inside quotes&quot;</td></tr>'))
  assert.ok(edgeHtml.includes('<tr><th>meta</th><td></td></tr>'))
  assert.ok(!edgeHtml.includes('owner: team-a'))
  assert.ok(edgeHtml.includes('<tr><th>tags</th><td>alpha, beta</td></tr>'))
  assert.ok(!edgeHtml.includes('tag note'))
  assert.ok(edgeHtml.includes('# literal heading inside block'))

  console.log('PASS: test_issue_8021_skill_picker_preview')
}

run().catch((err) => {
  console.error(err)
  process.exit(1)
})
