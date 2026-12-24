#!/usr/bin/env node
import { copyFileSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { transformSync } from 'esbuild'

const HERE = dirname(fileURLToPath(import.meta.url))
const FRONTEND_DIR = resolve(HERE, '..', '..')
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
  const out = transformSync(code, { loader: 'js', target: TARGET, sourcefile: relPath })
  writeFileSync(dst, out.code)
  translated += 1
}

console.log(
  `[build-shell-legacy] target=${TARGET} 转译 ${translated} 个文件，原样复制 ${copied} 个（vendor/非 js）-> ${OUT_DIR}`
)