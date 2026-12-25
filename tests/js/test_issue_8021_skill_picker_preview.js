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
    resolvePreviewErrorKey,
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
  assert.deepStrictEqual(cache.get('r:1'), { content: 'a' }) // touch r:1 -> r:2 becomes oldest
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

  // 6. Stale-response sequence discard semantics
  let seq = 0
  let applied = null
  async function simulatePreview(id, delayMs) {
    const mySeq = ++seq
    await new Promise((r) => setTimeout(r, delayMs))
    if (mySeq !== seq) return false
    applied = id
    return true
  }
  const [firstWon, secondWon] = await Promise.all([
    simulatePreview('old-slow', 25),
    simulatePreview('new-fast', 5),
  ])
  assert.strictEqual(firstWon, false)
  assert.strictEqual(secondWon, true)
  assert.strictEqual(applied, 'new-fast')

  console.log('PASS: test_issue_8021_skill_picker_preview')
}

run().catch((err) => {
  console.error(err)
  process.exit(1)
})
