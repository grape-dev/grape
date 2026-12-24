const assert = require('assert');
const fs = require('fs');
const path = require('path');

const VIEWS = path.resolve(__dirname, '../../src/api/frontend/app/src');
const COMPILED_MACROS = new Set([
  'defineProps', 'defineEmits', 'defineExpose', 'defineOptions', 'defineSlots',
  'defineModel', 'withDefaults', 'useSlots', 'useAttrs',
]);
const VUE_BUILTINS = new Set([
  'ref', 'reactive', 'computed', 'watch', 'watchEffect', 'watchPostEffect',
  'watchSyncEffect', 'onMounted', 'onBeforeUnmount', 'onUnmounted', 'onUpdated',
  'onActivated', 'onDeactivated', 'onServerPrefetch', 'provide', 'inject',
  'readonly', 'shallowRef', 'shallowReactive', 'shallowReadonly', 'toRef',
  'toRefs', 'toRaw', 'markRaw', 'customRef', 'triggerRef', 'unref', 'isRef',
  'isReactive', 'isReadonly', 'isProxy', 'nextTick', 'h', 'resolveComponent',
  'resolveDynamicComponent', 'defineAsyncComponent', 'useCssModule',
  'useCssVars', 'mergeProps', 'hydrateOnInteraction',
]);
const BROWSER_GLOBALS = new Set([
  'window', 'document', 'location', 'navigator', 'history', 'localStorage',
  'sessionStorage', 'console', 'setTimeout', 'clearTimeout', 'setInterval',
  'clearInterval', 'requestAnimationFrame', 'cancelAnimationFrame',
  'URLSearchParams', 'URL', 'FormData', 'Blob', 'File', 'FileReader',
  'fetch', 'AbortController', 'TextDecoder', 'TextEncoder', 'atob', 'btoa',
  'performance', 'alert', 'confirm', 'prompt', 'crypto', 'structuredClone',
  'escape', 'unescape',
  'queueMicrotask', 'CustomEvent', 'Event', 'IntersectionObserver',
  'ResizeObserver', 'MutationObserver', 'matchMedia', 'requestIdleCallback',
  'getComputedStyle', 'indexedDB', 'Worker', 'WebSocket', 'addEventListener',
  'removeEventListener', 'dispatchEvent', 'parseFloat', 'parseInt', 'isNaN',
  'isFinite', 'encodeURIComponent', 'decodeURIComponent', 'encodeURI',
  'decodeURI', 'JSON', 'Math', 'Date', 'Number', 'String', 'Boolean',
  'Array', 'Object', 'Symbol', 'Map', 'Set', 'WeakMap', 'WeakSet', 'Promise',
  'RegExp', 'Error', 'TypeError', 'RangeError', 'SyntaxError', 'BigInt',
  'Proxy', 'Reflect', 'Intl', 'arguments', 'undefined', 'NaN', 'Uint8Array', 'Int8Array', 'ArrayBuffer', 'DataView', 'Float32Array', 'Float64Array', 'Infinity',
  'globalThis',
]);
const KW = new Set([
  'if', 'for', 'while', 'switch', 'catch', 'return', 'typeof', 'new',
  'delete', 'void', 'in', 'of', 'do', 'else', 'function', 'async', 'await',
  'yield', 'throw', 'case', 'try', 'finally', 'with', 'break', 'continue',
  'class', 'extends', 'super', 'this', 'var', 'let', 'const', 'get', 'set',
  'static', 'import', 'export', 'default', 'from', 'as', 'require',
]);

function collectVueFiles(dir, out) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) collectVueFiles(p, out);
    else if (e.name.endsWith('.vue')) out.push(p);
  }
  return out;
}

function stripLiterals(js) {
  let out = '';
  let i = 0;
  const n = js.length;
  while (i < n) {
    const c = js[i];
    if (c === '/' && js[i + 1] === '/') {
      while (i < n && js[i] !== '\n') i++;
      out += ' ';
      continue;
    }
    if (c === '/' && js[i + 1] === '*') {
      const end = js.indexOf('*/', i + 2);
      i = end === -1 ? n : end + 2;
      out += ' ';
      continue;
    }
    if (c === "'" || c === '"' || c === '`') {
      let j = i + 1;
      while (j < n) {
        if (js[j] === '\\') { j += 2; continue; }
        if (js[j] === c) break;
        j++;
      }
      let head = out.slice(-200);
      if (/\bfrom\s*$/.test(head) || /\bimport\s*$/.test(head) || /\brequire\s*\(\s*$/.test(head)) {
        out += '"__mod__"';
      } else {
        out += '""';
      }
      i = (j < n ? j + 1 : n);
      continue;
    }
    if (c === '/' && i > 0) {
      let k = i - 1;
      while (k >= 0 && /\s/.test(js[k])) k--;
      const prev = k >= 0 ? js[k] : '';
      if ('=(,[!&|?:;{}'.includes(prev)) {
        const reEnd = (() => {
          let j = i + 1;
          let inClass = false;
          while (j < n) {
            if (js[j] === '\\') { j += 2; continue; }
            if (js[j] === '[') inClass = true;
            else if (js[j] === ']') inClass = false;
            else if (js[j] === '/' && !inClass) return j;
            j++;
          }
          return -1;
        })();
        if (reEnd !== -1) {
          i = reEnd + 1;
          out += ' ';
          continue;
        }
      }
    }
    out += c;
    i++;
  }
  return out;
}

function findCalls(js) {
  const calls = new Set();
  const parens = /([A-Za-z_$][\w$]*)\s*\(/g;
  let m;
  while ((m = parens.exec(js)) !== null) {
    const id = m[1];
    const idx = m.index + m[1].length;
    let k = idx;
    while (k < js.length && /\s/.test(js[k])) k++;
    if (js[k] === ':') continue;
    const parenClose = js.indexOf(')', k);
    if (parenClose !== -1) {
      let q = parenClose + 1;
      while (q < js.length && /\s/.test(js[q])) q++;
      if (js[q] === '{') continue;
    }
    const before = js.slice(Math.max(0, m.index - 2), m.index);
    if (before.endsWith('.') || before.endsWith('?.')) continue;
    if (KW.has(id)) continue;
    calls.add(id);
  }
  return calls;
}

function findDefinitions(js) {
  const defs = new Set();
  let m;
  const fnRe = /(?:^|\n)\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)/g;
  while ((m = fnRe.exec(js)) !== null) {
    defs.add(m[1]);
    const head = js.slice(m.index);
    const ps = head.slice(0, head.indexOf(')') + 1).match(/\(([^)]*)\)/);
    if (ps) {
      for (const raw of ps[1].split(',')) {
        const name = raw.replace(/=.*$/, '').replace(/[\{\}\[\]]/g, '').trim()
          .split(':')[0].split('.')[0].split('...').pop().trim();
        if (name && /^[A-Za-z_$][\w$]*$/.test(name)) defs.add(name);
      }
    }
  }
  const anonRe = /\bfunction\s*\(([^)]*)\)/g;
  while ((m = anonRe.exec(js)) !== null) {
    for (const raw of m[1].split(',')) {
      const name = raw.replace(/=.*$/, '').trim();
      if (name && /^[A-Za-z_$][\w$]*$/.test(name)) defs.add(name);
    }
  }
  const arrowRe = /(?:^|[\n=([,;{]\s*)\(([^)]*)\)\s*=>/g;
  while ((m = arrowRe.exec(js)) !== null) {
    for (const raw of m[1].split(',')) {
      const name = raw.replace(/=.*$/, '').replace(/[\{\}\[\]]/g, '').trim().split(':')[0].trim();
      if (name && /^[A-Za-z_$][\w$]*$/.test(name)) defs.add(name);
    }
  }
  const singleArrowRe = /(?:^|[\n=([,;{]\s*)([A-Za-z_$][\w$]*)\s*=>/g;
  while ((m = singleArrowRe.exec(js)) !== null) defs.add(m[1]);
  const declRe = /(?:^|\n)[ \t]*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)/g;
  while ((m = declRe.exec(js)) !== null) defs.add(m[1]);
  const destructuredRe = /(?:^|\n)[ \t]*(?:export\s+)?(?:const|let|var)\s*\{([\s\S]*?)\}\s*=/g;
  while ((m = destructuredRe.exec(js)) !== null) {
    for (const raw of m[1].split(',')) {
      let name = raw.trim().replace(/^\.\.\./, '');
      if (!name) continue;
      const colon = name.indexOf(':');
      if (colon >= 0) name = name.slice(colon + 1).trim();
      name = name.replace(/=.*$/, '').trim();
      if (/^[A-Za-z_$][\w$]*$/.test(name)) defs.add(name);
    }
  }
  const imRe = /import\s+([^'"]+?)\s+from\s+"__mod__"/g;
  while ((m = imRe.exec(js)) !== null) {
    const clause = m[1];
    const def = clause.match(/^([A-Za-z_$][\w$]*)$/);
    if (def) defs.add(def[1]);
    const named = clause.match(/\{([\s\S]*)\}/);
    if (named) {
      named[1].split(',').forEach((piece) => {
        const seg = piece.trim();
        if (!seg) return;
        const as = seg.split(/\s+as\s+/);
        const name = (as[1] || as[0]).trim();
        if (name && /^[A-Za-z_$][\w$]*$/.test(name)) defs.add(name);
      });
    }
    const ns = clause.match(/\*\s+as\s+([A-Za-z_$][\w$]*)/);
    if (ns) defs.add(ns[1]);
  }
  return defs;
}

let checked = 0;
let problems = [];

for (const file of collectVueFiles(VIEWS, [])) {
  const src = fs.readFileSync(file, 'utf8');
  const sm = src.match(/<script\s+setup[^>]*>([\s\S]*?)<\/script>/);
  if (!sm) continue;
  checked++;
  const js = stripLiterals(sm[1]);
  const defs = findDefinitions(js);
  const propsMatch = js.match(/defineProps\(\{([\s\S]*?)\}\)/);
  if (propsMatch) {
    for (const pm of propsMatch[1].match(/[A-Za-z_$][\w$]*(?=\s*:\s*\{)/g) || []) defs.add(pm);
  }
  for (const id of findCalls(js)) {
    if (defs.has(id)) continue;
    if (COMPILED_MACROS.has(id) || VUE_BUILTINS.has(id) || BROWSER_GLOBALS.has(id)) continue;
    if (id === 'require' || id === 'module' || id === 'exports') continue;
    problems.push(`${path.relative(VIEWS, file)}: 未定义标识符「${id}」被调用（合并丢档/删函数未清调用）`);
  }
}

for (const p of problems.slice(0, 12)) console.log('  ✗ ' + p);
assert.deepStrictEqual(problems, [],
  `发现 ${problems.length} 处悬空调用（${checked} 个视图已扫描）。` +
  '回归形态：onMounted 调用被合并丢掉定义的函数 → 挂载即 ReferenceError（PR #2871 P0-1 实录）。' +
  '修复：补回定义或删除调用；不要用 try/catch 吞掉。');
console.log(`\n#悬空标识符门禁通过（${checked} 个视图，0 处未定义调用）`);
