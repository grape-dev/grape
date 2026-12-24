const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '../..');
const VIEWS = path.join(ROOT, 'src/api/frontend/app/src');

let failures = [];
let files = 0;
let count = 0;

function walk(dir) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) walk(p);
    else if (e.name.endsWith('.vue')) check(p);
  }
}

function check(file) {
  files++;
  const src = fs.readFileSync(file, 'utf8');
  const rel = path.relative(ROOT, file);
  const bare = [...src.matchAll(/<template\s*>/g)];
  count++;
  if (bare.length > 1) {
    const line = src.slice(0, bare[1].index).split('\n').length;
    failures.push(`${rel}:${line} 出现第 ${bare.length} 个裸 <template>（只允许 SFC 根）；片段请用 <span>/<div> 或加 v-if/v-for`);
  }
  count++;
  if (bare.length === 0) {
    failures.push(`${rel}: 找不到 SFC 根 <template>`);
  }
}

walk(VIEWS);

if (failures.length) {
  console.error('FAIL vue template hygiene:');
  failures.forEach((f) => console.error('  - ' + f));
  process.exit(1);
}
console.log(`PASS vue template hygiene (${files} .vue files scanned, ${count} checks)`);
