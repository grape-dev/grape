
const assert = require('assert');

function mkEngine(id, status) {
  return { id: id, name: 'eng-' + id, status: status || 'online', tags: ['coding'], scope: 'global' };
}

function _filterAvailableEngineIds(engineIds, agentEngines, agentType) {
  if (!agentEngines || !agentEngines[agentType] || !agentEngines[agentType].length) {
    return engineIds || [];
  }
  const availMap = {};
  agentEngines[agentType].forEach(function(e) {
    if (e.status === 'online' || e.status === 'recently_lost') availMap[e.id] = true;
  });
  return (engineIds || []).filter(function(id) { return availMap[id]; });
}


function testFiltersOfflineEngines() {
  const agentEngines = {
    coding: [
      mkEngine(1, 'online'),
      mkEngine(2, 'offline'),
      mkEngine(3, 'about_to_gc'),
    ],
  };
  const result = _filterAvailableEngineIds([1, 2, 3], agentEngines, 'coding');
  assert.deepStrictEqual(result, [1], 'offline/about_to_gc engines should be filtered out');
  console.log('  PASS: offline/about_to_gc engines filtered out');
}

function testKeepsRecentlyLost() {
  const agentEngines = {
    coding: [
      mkEngine(1, 'online'),
      mkEngine(2, 'recently_lost'),
      mkEngine(3, 'offline'),
    ],
  };
  const result = _filterAvailableEngineIds([1, 2, 3], agentEngines, 'coding');
  assert.deepStrictEqual(result, [1, 2], 'recently_lost engines should be kept');
  console.log('  PASS: recently_lost engines kept');
}

function testAllOffline() {
  const agentEngines = {
    coding: [
      mkEngine(1, 'offline'),
      mkEngine(2, 'about_to_gc'),
    ],
  };
  const result = _filterAvailableEngineIds([1, 2], agentEngines, 'coding');
  assert.deepStrictEqual(result, [], 'all offline engines should return empty');
  console.log('  PASS: all offline engines return empty');
}

function testFallbackWhenAgentEnginesEmpty() {
  const result = _filterAvailableEngineIds([1, 2, 3], {}, 'coding');
  assert.deepStrictEqual(result, [1, 2, 3], 'empty agentEngines should fallback to original ids');
  console.log('  PASS: empty agentEngines fallback to original');
}

function testFallbackWhenAgentEnginesNull() {
  const result = _filterAvailableEngineIds([1, 2, 3], null, 'coding');
  assert.deepStrictEqual(result, [1, 2, 3], 'null agentEngines should fallback to original ids');
  console.log('  PASS: null agentEngines fallback to original');
}

function testFallbackWhenAgentTypeMissing() {
  const agentEngines = { sre: [mkEngine(1, 'online')] };
  const result = _filterAvailableEngineIds([1, 2, 3], agentEngines, 'coding');
  assert.deepStrictEqual(result, [1, 2, 3], 'missing agentType should fallback to original ids');
  console.log('  PASS: missing agentType fallback to original');
}

function testFallbackWhenAgentTypeEmptyList() {
  const agentEngines = { coding: [] };
  const result = _filterAvailableEngineIds([1, 2, 3], agentEngines, 'coding');
  assert.deepStrictEqual(result, [1, 2, 3], 'empty agentType list should fallback to original ids');
  console.log('  PASS: empty agentType list fallback to original');
}

function testEmptyEngineIds() {
  const agentEngines = { coding: [mkEngine(1, 'online')] };
  const result = _filterAvailableEngineIds([], agentEngines, 'coding');
  assert.deepStrictEqual(result, [], 'empty engineIds should return empty');
  console.log('  PASS: empty engineIds returns empty');
}

function testNullEngineIds() {
  const agentEngines = { coding: [mkEngine(1, 'online')] };
  const result = _filterAvailableEngineIds(null, agentEngines, 'coding');
  assert.deepStrictEqual(result, [], 'null engineIds should return empty');
  console.log('  PASS: null engineIds returns empty');
}

function testEngineRecoveryRestoresCount() {
  const agentEnginesBefore = {
    coding: [mkEngine(1, 'online'), mkEngine(2, 'offline')],
  };
  const before = _filterAvailableEngineIds([1, 2], agentEnginesBefore, 'coding');
  assert.deepStrictEqual(before, [1], 'offline engine should not count');

  const agentEnginesAfter = {
    coding: [mkEngine(1, 'online'), mkEngine(2, 'online')],
  };
  const after = _filterAvailableEngineIds([1, 2], agentEnginesAfter, 'coding');
  assert.deepStrictEqual(after, [1, 2], 'recovered engine should count again');
  console.log('  PASS: engine recovery restores count');
}

function testEngineIdNotInAgentEngines() {
  const agentEngines = { coding: [mkEngine(1, 'online')] };
  const result = _filterAvailableEngineIds([1, 99], agentEngines, 'coding');
  assert.deepStrictEqual(result, [1], 'engine id not in agentEngines should be filtered out');
  console.log('  PASS: unknown engine id filtered out');
}

function testAllOnline() {
  const agentEngines = {
    coding: [mkEngine(1, 'online'), mkEngine(2, 'online'), mkEngine(3, 'online')],
  };
  const result = _filterAvailableEngineIds([1, 2, 3], agentEngines, 'coding');
  assert.strictEqual(result.length, 3, 'all online engines should be kept');
  console.log('  PASS: all online engines kept');
}

console.log('Issue #249: Engine Count Sync Tests\n');

let passed = 0, failed = 0;
const tests = [
  testFiltersOfflineEngines,
  testKeepsRecentlyLost,
  testAllOffline,
  testFallbackWhenAgentEnginesEmpty,
  testFallbackWhenAgentEnginesNull,
  testFallbackWhenAgentTypeMissing,
  testFallbackWhenAgentTypeEmptyList,
  testEmptyEngineIds,
  testNullEngineIds,
  testEngineRecoveryRestoresCount,
  testEngineIdNotInAgentEngines,
  testAllOnline,
];

for (const t of tests) {
  try {
    t();
    passed++;
  } catch (e) {
    console.log('  FAIL:', e.message);
    failed++;
  }
}

console.log('\n' + passed + ' passed, ' + failed + ' failed');
if (failed > 0) process.exit(1);
