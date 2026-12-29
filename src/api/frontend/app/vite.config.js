import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'
import { readFileSync } from 'node:fs'

// Issue #4338：浏览器基线单一来源（browser-baseline.json）。package.json 的
// browserslist 与 scripts/check_frontend_syntax_target.py 的断言都对齐这里，
// 三处不一致即被门禁判 FAIL。
const BROWSER_BASELINE = JSON.parse(
  readFileSync(new URL('./browser-baseline.json', import.meta.url), 'utf8')
)

// rollup input：closeBundle（Issue #7036 的 bundle-manifest 产出）需要读每个 entry 源的
// 注入清单，故提为常量复用；新增 entry 必须同时进这里与 tests 的棘轮覆盖面。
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

// Vue refactor (phase 2): two output kinds
// 1. SPA at frontend/static-dist (base /static-vue/) — standalone migrated pages
// 2. view entry chunks copied to frontend/shell/js/vue/ — Vue views mounted INSIDE
//    the legacy shell (index.html + app.js), replacing js/pages/*.js modules batch by
//    batch. These chunks keep the legacy global contract (renderMyFeedback etc.) and
//    reuse legacy I18N/API/app globals, so behavior stays identical.
//    (Chunks are built into static-dist/viewjs/ then copied by a post-build step,
//    because rollup forbids ../ relative output patterns.)
export default defineConfig({
  plugins: [
    vue(),
    {
      name: 'copy-view-chunks',
      closeBundle() {
        const fs = require('node:fs')
        const path = require('node:path')
        // 2026-11-12 单一产物：不再把 chunk 拷到 legacy/js/{vue,assets}（那是同一份构建的副本）。
        // 旧壳 index.html 直接吃 /static-vue/viewjs/*.js，entry 注入 /static-vue/assets/*.css。
        const assetsDir = path.resolve(__dirname, '../static-dist/assets')
        const dstAssets = assetsDir
        fs.mkdirSync(path.join(dstAssets, 'viewcss'), { recursive: true })
        // 空目录 / 产物目录缺失一律跳过：closeBundle 之前曾因为 readdir/read 直接
        // 抛 ENOENT 让 `npm run build` 失败，真实的构建错误反而被这个二次异常盖住。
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
          // ImChannel 同时被 im-channel 与 account-view 引用后，Vite 会把它的样式拆成共享
          // CSS chunk（ImChannel-<hash>.css），两种命名都要归到 im-channel.css 进 all-views。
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
          // 共享组件（跨两个 entry 使用 → Vite 拆成独立 CSS chunk，必须给稳定名让 entry 引）
          'bind-dialog': /^BindDialog-.*\.css$/i,
          'pat-dialog': /^PatDialog-.*\.css$/i,
          'cred-repo-row': /^CredRepoRow-.*\.css$/i,
          // OpenTiny TinyLoading 主题样式：多个 view 共用 -> 独立共享 CSS chunk，须并入 all-views
          'tiny-loading-tip': /^TinyLoadingTip-.*\.css$/i,
          // TinyPager 分页组件随 usePagination 共享 chunk 抽出的 CSS，须并入 all-views
          'tiny-pager': /^(?:TinyPager|usePagination)-.*\.css$/i,
          // LLM 凭据弹窗：AccountView(user) 与 SettingsView(repo) 两个 entry 共用 →
          // Vite 拆成独立 CSS chunk；不进这张表就没有任何 <link> 加载它（entry 自注入已废弃），
          // 组件样式会整段失效（表单控件落回 UA 默认灰底黑边）。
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
          // Issue #3169：插件市场视图（entry 名 plugins；兼容组件名 PluginMarketView 拆出的独立 CSS chunk）
          plugins: /^([pP]lugins?|[pP]lugin-[mM]arket-[vV]iew)-.*\.css$/i,
          'sandbox-view': /^sandbox-[vV]iew-.*\.css$/i,
          }
        for (const [name, re] of Object.entries(viewCssMap)) {
          const hit = assets.find((f) => re.test(f))
          // 没有匹配产物（entry 未产出 CSS / 该构建不包含这一页）就跳过，不生成空文件。
          if (hit) fs.copyFileSync(path.join(assetsDir, hit), path.join(dstAssets, 'viewcss', name + '.css'))
        }
        // ag-ui.css = concat of all AG* component css (stable aggregate for shell views)
        // 这里不能加 i 标志：`i` 会让 `agent-view-*.css`（ag + ent + -）和
        // `ag-ui.css` 自己都命中聚合模式，把别的页面样式滚进 AG 组件块
        // （实测 5056B → 11564B，ag-ui.css 指纹连带漂移）。AG 组件名统一以大写
        // `AG` 开头，保持大小写敏感即精确，另外显式排除聚合产物自身。
        const AG_CSS = /^AG[A-Za-z]+-.*\.css$/
        const agCss = assets
          .filter((f) => f !== AG_AGGREGATE && AG_CSS.test(f))
          .sort()
          .map((f) => fs.readFileSync(path.join(assetsDir, f), 'utf8'))
          .join('\n')
        // UX P0-1 构建期断言：管理台独立文档只加载 admin-view.css + ag-ui.css。
        // AGModal/AGButton 的 scoped CSS 必须真的进了共享聚合块，否则删除确认弹窗
        // 会再次变成无样式、渲染在视口之外（无断言时构建仍会“成功”）。
        if (!agCss.trim()) {
          console.warn('[vite] no AG component CSS emitted; skip AG CSS bundle assertions')
        } else {
          for (const required of ['.a-modal__mask', '.a-btn']) {
            if (!agCss.includes(required)) {
              throw new Error(`[vite] AG component CSS bundle missing ${required}; admin modal would be invisible`)
            }
          }
        }
        // admin-view.css 由上面的复制步骤产出；正则大小写不敏感后仍然可能「这次构建
        // 根本没有 admin 页产物」——缺文件按跳过处理，不让 ENOENT 把构建变红。
        const adminCssFile = path.join(dstAssets, 'viewcss', 'admin-view.css')
        const adminViewCss = fs.existsSync(adminCssFile) ? fs.readFileSync(adminCssFile, 'utf8') : ''
        if (!adminViewCss) {
          console.warn('[vite] admin-view.css not produced in this build; skip fallback assertion')
        } else if (!adminViewCss.includes('.a-modal__mask')) {
          throw new Error('[vite] admin-view.css missing .a-modal__mask fallback')
        }
        fs.writeFileSync(path.join(dstAssets, 'ag-ui.css'), agCss)
        // bridge tokens (hand-maintained, stable name)
        fs.copyFileSync(
          path.resolve(__dirname, './src/styles/bridge.css'),
          path.join(dstAssets, 'bridge.css')
        )
        // 全站基础样式（原 legacy/css）：单一来源 = app/src/styles/global，产物固定名进 assets/css/
        const globalCss = path.resolve(__dirname, './src/styles/global')
        const dstGlobal = path.join(dstAssets, 'css')
        fs.mkdirSync(dstGlobal, { recursive: true })
        for (const f of ['tokens.css', 'app.css', 'auth.css']) {
          fs.copyFileSync(path.join(globalCss, f), path.join(dstGlobal, f))
        }

        // 2026-11-16：view 级 CSS 合并成一份「阻塞式」产物，由 shell 的 <head> 直接引入。
        // 背景：原来每个 entry 在模块求值时 createElement('link') 注入自己的 css，
        // 而老壳是同步 mount 的 → 首帧渲染出无样式界面（第二次刷新因缓存命中才正常）。
        // 现在 CSS 在 <head> 里随 HTML 阻塞加载，首帧就有样式；各 entry 不再各自注入。
        // view 的 scoped 样式都带 data-v-* 前缀，合并成一份不会互相污染。
        const viewCssDir = path.join(dstAssets, 'viewcss')
        // admin-view.css 必须排除：AdminView.vue 的 <style> 是**非 scoped** 的（.ct/.tb/.card 等
        // 都是全局选择器，最大宽度 980px 就是壳内容区的），只该在 admin.html 里加载。
        // 一旦并进全站 bundle 会把主壳内容压到 980px（表现为“只显示半屏”）。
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

        // Issue #7036：构建来源 manifest，供发布门禁（scripts/verify_frontend_release.py）
        // 的断言②使用——build_commit 必须等于 HEAD 或是 HEAD 的后代，产物由更早的源码
        // 构建出来即不得出包。键与产物的绑定由门禁直接从 viewjs/assets 产物复算，
        // 摘要不进 manifest（摘要算法单一实现留在 scripts/frontend_bundle_source.py）。
        // 无 git 环境时 commit 记 null——门禁对 null 判 FAIL（fail-closed，不许无源出包）。
        {
          const { execSync } = require('node:child_process')
          let buildCommit = null
          try {
            buildCommit = execSync('git rev-parse HEAD', { cwd: path.resolve(__dirname, '..') })
              .toString().trim()
          } catch { /* 门禁对 null commit 判 FAIL */ }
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
    // Issue #4338：语法下限 = browser-baseline.json 的 syntaxTarget（es2019，比
    // browserslist 基线更严）：?. / ?? / ??= / ||= / &&= 一律下转，产物门禁
    // scripts/check_frontend_syntax_target.py 对这些算符命中 0 才算通过。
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
