import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'
import { readFileSync } from 'node:fs'

const BROWSER_BASELINE = JSON.parse(
  readFileSync(new URL('./browser-baseline.json', import.meta.url), 'utf8')
)

const ROLLUP_INPUT = {
  index: fileURLToPath(new URL('./index.html', import.meta.url)),
  'login-view': fileURLToPath(new URL('./src/views/entries/login-view.js', import.meta.url)),
  'register-view': fileURLToPath(new URL('./src/views/entries/register-view.js', import.meta.url)),
  'forgot-view': fileURLToPath(new URL('./src/views/entries/forgot-view.js', import.meta.url)),
  'my-feedback': fileURLToPath(new URL('./src/views/entries/my-feedback.js', import.meta.url)),
  'my-feedback-detail': fileURLToPath(
    new URL('./src/views/entries/my-feedback-detail.js', import.meta.url)
  ),
  'im-channel': fileURLToPath(new URL('./src/views/entries/im-channel.js', import.meta.url)),
  organizations: fileURLToPath(new URL('./src/views/entries/organizations.js', import.meta.url)),
  pipeline: fileURLToPath(new URL('./src/views/entries/pipeline.js', import.meta.url)),
  'agent-view': fileURLToPath(new URL('./src/views/entries/agent-view.js', import.meta.url)),
  'scene-market': fileURLToPath(new URL('./src/views/entries/scene-market.js', import.meta.url)),
  'skills-view': fileURLToPath(new URL('./src/views/entries/skills-view.js', import.meta.url)),
  'chat-view': fileURLToPath(new URL('./src/views/entries/chat-view.js', import.meta.url)),
  'account-view': fileURLToPath(new URL('./src/views/entries/account-view.js', import.meta.url)),
  'permissions-view': fileURLToPath(new URL('./src/views/entries/permissions-view.js', import.meta.url)),
  'onboarding-view': fileURLToPath(new URL('./src/views/entries/onboarding-view.js', import.meta.url)),
  'event-view': fileURLToPath(new URL('./src/views/entries/event-view.js', import.meta.url)),
  'issues-view': fileURLToPath(new URL('./src/views/entries/issues-view.js', import.meta.url)),
  'autopilot-view': fileURLToPath(new URL('./src/views/entries/autopilot-view.js', import.meta.url)),
  'runtimes-view': fileURLToPath(new URL('./src/views/entries/runtimes-view.js', import.meta.url)),
  'dashboard-view': fileURLToPath(new URL('./src/views/entries/dashboard-view.js', import.meta.url)),
  'observability-view': fileURLToPath(new URL('./src/views/entries/observability-view.js', import.meta.url)),
  'repos-view': fileURLToPath(new URL('./src/views/entries/repos-view.js', import.meta.url)),
  'knowledge-view': fileURLToPath(new URL('./src/views/entries/knowledge-view.js', import.meta.url)),
  'feedback-dialog': fileURLToPath(new URL('./src/views/entries/feedback-dialog.js', import.meta.url)),
  'admin-view': fileURLToPath(new URL('./src/views/entries/admin-view.js', import.meta.url)),
  plugins: fileURLToPath(new URL('./src/views/entries/plugins.js', import.meta.url)),
  'sandbox-view': fileURLToPath(new URL('./src/views/entries/sandbox-view.js', import.meta.url)),
}

export default defineConfig({
  plugins: [
    vue(),
    {
      name: 'copy-view-chunks',
      closeBundle() {
        const fs = require('node:fs')
        const path = require('node:path')
        const assetsDir = path.resolve(__dirname, '../static-dist/assets')
        const dstAssets = assetsDir
        fs.mkdirSync(path.join(dstAssets, 'viewcss'), { recursive: true })
        const readdirIfExists = (dir) => {
          try {
            return fs.readdirSync(dir)
          } catch (err) {
            if (err && err.code === 'ENOENT') {
              console.warn('[vite] skip missing dir: ' + dir)
              return []
            }
            throw err
          }
        }
        const assets = readdirIfExists(assetsDir)
        const AG_AGGREGATE = 'ag-ui.css'
        const viewCssMap = {
          'login-view': /^[lL]ogin-[vV]iew-.*\.css$/i,
          'register-view': /^[rR]egister-[vV]iew-.*\.css$/i,
          'forgot-view': /^[fF]orgot-[vV]iew-.*\.css$/i,
          'my-feedback': /^my-feedback-.*\.css$/i,
          'my-feedback-detail': /^my-feedback-detail-.*\.css$/i,
          'im-channel': /^(?:im-channel|ImChannel)-.*\.css$/i,
          organizations: /^organizations-.*\.css$/i,
          pipeline: /^[pP]ipeline-.*\.css$/i,
          'agent-view': /^[aA]gent-[vV]iew-.*\.css$/i,
          'scene-market': /^scene-market-.*\.css$/i,
          'skills-view': /^skills-[vV]iew-.*\.css$/i,
          'chat-view': /^chat-[vV]iew-.*\.css$/i,
          'account-view': /^account-[vV]iew-.*\.css$/i,
          'permissions-view': /^[pP]ermissions-[vV]iew-.*\.css$/i,
          'onboarding-view': /^[oO]nboarding-[vV]iew-.*\.css$/i,
          'bind-dialog': /^BindDialog-.*\.css$/i,
          'pat-dialog': /^PatDialog-.*\.css$/i,
          'cred-repo-row': /^CredRepoRow-.*\.css$/i,
          'tiny-loading-tip': /^TinyLoadingTip-.*\.css$/i,
          'llm-cred-manager': /^LlmCredManager-.*\.css$/i,
          'event-view': /^event-[vV]iew-.*\.css$/i,
          'issues-view': /^issues-[vV]iew-.*\.css$/i,
          'autopilot-view': /^autopilot-[vV]iew-.*\.css$/i,
          'runtimes-view': /^runtimes-[vV]iew-.*\.css$/i,
          'dashboard-view': /^dashboard-[vV]iew-.*\.css$/i,
          'observability-view': /^observability-[vV]iew-.*\.css$/i,
          'repos-view': /^repos-[vV]iew-.*\.css$/i,
          'knowledge-view': /^knowledge-[vV]iew-.*\.css$/i,
          'feedback-dialog': /^feedback-[dD]ialog-.*\.css$/i,
          'admin-view': /^admin-[vV]iew-.*\.css$/i,
          plugins: /^([pP]lugins?|[pP]lugin-[mM]arket-[vV]iew)-.*\.css$/i,
          'sandbox-view': /^sandbox-[vV]iew-.*\.css$/i,
          }
        for (const [name, re] of Object.entries(viewCssMap)) {
          const hit = assets.find((f) => re.test(f))
          if (hit) fs.copyFileSync(path.join(assetsDir, hit), path.join(dstAssets, 'viewcss', name + '.css'))
        }
        const AG_CSS = /^AG[A-Za-z]+-.*\.css$/
        const agCss = assets
          .filter((f) => f !== AG_AGGREGATE && AG_CSS.test(f))
          .sort()
          .map((f) => fs.readFileSync(path.join(assetsDir, f), 'utf8'))
          .join('\n')
        if (!agCss.trim()) {
          console.warn('[vite] no AG component CSS emitted; skip AG CSS bundle assertions')
        } else {
          for (const required of ['.a-modal__mask', '.a-btn']) {
            if (!agCss.includes(required)) {
              throw new Error(`[vite] AG component CSS bundle missing ${required}; admin modal would be invisible`)
            }
          }
        }
        const adminCssFile = path.join(dstAssets, 'viewcss', 'admin-view.css')
        const adminViewCss = fs.existsSync(adminCssFile) ? fs.readFileSync(adminCssFile, 'utf8') : ''
        if (!adminViewCss) {
          console.warn('[vite] admin-view.css not produced in this build; skip fallback assertion')
        } else if (!adminViewCss.includes('.a-modal__mask')) {
          throw new Error('[vite] admin-view.css missing .a-modal__mask fallback')
        }
        fs.writeFileSync(path.join(dstAssets, 'ag-ui.css'), agCss)
        fs.copyFileSync(
          path.resolve(__dirname, './src/styles/bridge.css'),
          path.join(dstAssets, 'bridge.css')
        )
        const globalCss = path.resolve(__dirname, './src/styles/global')
        const dstGlobal = path.join(dstAssets, 'css')
        fs.mkdirSync(dstGlobal, { recursive: true })
        for (const f of ['tokens.css', 'app.css', 'auth.css']) {
          fs.copyFileSync(path.join(globalCss, f), path.join(dstGlobal, f))
        }

        const viewCssDir = path.join(dstAssets, 'viewcss')
        const viewFiles = fs
          .readdirSync(viewCssDir)
          .filter((f) => f.endsWith('.css') && f !== 'admin-view.css' && f !== 'all-views.css')
          .sort()
        const bundle = [
          fs.readFileSync(path.join(dstAssets, 'bridge.css'), 'utf8'),
          fs.readFileSync(path.join(dstAssets, 'ag-ui.css'), 'utf8'),
          ...viewFiles.map((f) => fs.readFileSync(path.join(viewCssDir, f), 'utf8')),
        ].join('\n')
        fs.writeFileSync(path.join(viewCssDir, 'all-views.css'), bundle)
        console.log(`wrote view css bundle -> ${path.join(viewCssDir, 'all-views.css')} (${viewFiles.length} views)`)

        console.log('wrote global css -> ' + dstGlobal)
        console.log(`wrote stable view css/assets -> ${dstAssets}`)

        {
          const { execSync } = require('node:child_process')
          let buildCommit = null
          try {
            buildCommit = execSync('git rev-parse HEAD', { cwd: path.resolve(__dirname, '..') })
              .toString().trim()
          } catch {  }
          const manifest = {
            build_commit: buildCommit,
            built_at: new Date().toISOString(),
          }
          fs.writeFileSync(
            path.join(dstAssets, '..', 'bundle-manifest.json'),
            JSON.stringify(manifest, null, 2) + '\n'
          )
          console.log(`wrote bundle manifest -> ${path.join(dstAssets, '..', 'bundle-manifest.json')} ` +
            `(build_commit=${buildCommit || 'null'})`)
        }
      },
    },
  ],
  base: '/static-vue/',
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  build: {
    outDir: '../static-dist',
    emptyOutDir: true,
    target: BROWSER_BASELINE.syntaxTarget,
    rollupOptions: {
      input: ROLLUP_INPUT,
      output: {
        entryFileNames: (chunkInfo) =>
          chunkInfo.name === 'index' ? 'assets/index-[hash].js' : 'viewjs/[name].js',
      },
    },
  },
})
