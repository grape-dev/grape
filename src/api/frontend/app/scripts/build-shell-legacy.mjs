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
 * 在该目录存在时把 `/static/js` 优先挂到它上面，未构建环境回退源码目录（页面
 * 仍可用，只是没有兼容转译）。
 *
 * 约定：
 * - `shell/js/vendor/**` 是第三方压缩产物，字节级原样复制（转译它等于自己维护
 *   vendor 包），产物门禁同样跳过该子目录。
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
const VENDOR_DIR = 'vendor'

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

  if (relPath === VENDOR_DIR || relPath.startsWith(VENDOR_DIR + '/')) {
    copyFileSync(file, dst)
    copied += 1
    continue
  }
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

console.log(
  `[build-shell-legacy] target=${TARGET} 转译 ${translated} 个文件，原样复制 ${copied} 个（vendor/非 js）-> ${OUT_DIR}`
)