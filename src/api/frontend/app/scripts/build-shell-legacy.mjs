#!/usr/bin/env node
/**
 * Issue #4338：legacy shell JS 构建期转译。
 *
 * 背景：`src/api/frontend/shell/js/**` 由 StaticFiles 原样下发（src/api/spa.py），
 * 不在任何构建链路里——源码中的 `?.` / `??` / 逻辑赋值在 Chrome<80 上一解析就
 * 整页 SyntaxError（生产 Faro：单会话 24 条，22 个资源）。
 *
 * 做法：以 browser-baseline.json 的 syntaxTarget（es2019）为语法下限，把
 * `shell/js/**` 逐个转译到构建产物目录 `shell-dist/js/`；`src/api/frontend_assets.py`
 * 在产物哨兵文件（`shell-dist/js/api.js`）存在时把 `/static/js` 优先挂到它上面，
 * 未构建环境回退源码目录（页面仍可用，只是没有兼容转译）。
 *
 * 约定：
 * - `shell/js/vendor/**` 与源码 JS 一样参与转译：vendor 是线上实际下发资源，
 *   `marked.min.js` 等压缩包本身含 `?.` / `??`，跳过转译等于把 SyntaxError 留给
 *   Safari 13 等只支持 ES2019 的引擎。转译后同样接受产物门禁扫描（`vendor/` 不再豁免）。
 * - 运行期 API（如 `Array.prototype.at`）转译不会降级，由入口 `browser-check.js` 补齐。
 * - 输出文件名与源码一一对应（`/static/js/api.js` 等 URL 不变，`?v=` 机制不变）。
 * - 每次构建先清空输出目录，避免源文件删除后残留旧产物继续被下发。
 */
import { copyFileSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { transformSync } from 'esbuild'

const HERE = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(HERE, '..', '..') // src/api/frontend
const SRC_DIR = join(FRONTEND_DIR, 'shell', 'js')
const OUT_DIR = join(FRONTEND_DIR, 'shell-dist', 'js')

const baseline = JSON.parse(readFileSync(join(HERE, '..', 'browser-baseline.json'), 'utf8'))
const TARGET = baseline.syntaxTarget

function walk(dir) {
  const files = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) files.push(...walk(full))
    else files.push(full)
  }
  return files
}

function rel(p) {
  return relative(SRC_DIR, p).split(sep).join('/')
}

if (!readdirSync(SRC_DIR, { withFileTypes: true }).length) {
  console.error(`[build-shell-legacy] FATAL: 源目录为空或不存在: ${SRC_DIR}`)
  process.exit(1)
}

rmSync(OUT_DIR, { recursive: true, force: true })
mkdirSync(OUT_DIR, { recursive: true })

let translated = 0
let copied = 0
for (const file of walk(SRC_DIR)) {
  const relPath = rel(file)
  const dst = join(OUT_DIR, relPath)
  mkdirSync(dirname(dst), { recursive: true })

  if (!relPath.endsWith('.js')) {
    copyFileSync(file, dst)
    copied += 1
    continue
  }

  const code = readFileSync(file, 'utf8')
  // 不设 format：shell js 是 classic script（依赖全局 var/function 契约），
  // 包成 iife/esm 会切断 window.API / window.app 等跨文件全局。
  const out = transformSync(code, { loader: 'js', target: TARGET, sourcefile: relPath })
  writeFileSync(dst, out.code)
  translated += 1
}

const shellIndex = readFileSync(join(FRONTEND_DIR, 'shell', 'index.html'), 'utf8')
const verMatch = shellIndex.match(/\/static\/js\/app\.js\?v=(\d+)/)
const cacheMatch = shellIndex.match(/__I18N_CACHE_VER__\s*=\s*['"]([^'"]+)['"]/)
if (!verMatch || !cacheMatch) {
  console.error('[build-shell-legacy] FATAL: shell/index.html 缺少 app.js?v= 或 __I18N_CACHE_VER__ 标记')
  process.exit(1)
}
writeFileSync(join(OUT_DIR, 'build-stamp.json'), JSON.stringify({
  app_js_version: verMatch[1],
  i18n_cache_ver: cacheMatch[1],
}, null, 2) + '\n')

console.log(
  `[build-shell-legacy] target=${TARGET} 转译 ${translated} 个文件，原样复制 ${copied} 个（vendor/非 js）-> ${OUT_DIR}`
)