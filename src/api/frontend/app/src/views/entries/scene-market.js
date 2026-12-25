import { createApp } from 'vue'
import SceneMarket from '../SceneMarket.vue'

// Batch 4 (scene-market): legacy shell contract —
//   renderSceneMarket()        : app.js nav('scene-market')
//   renderSceneDetail(marketId): app.js nav('scene-detail', param) AND skills.js
//                                back-navigation (called without nav, must mount fresh)
// Mounted fresh on every call, so list state resets like the old module did.
let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) { /* 未挂载/已卸载则忽略 */ } _app = null }
  el.innerHTML = ''
  _app = createApp(SceneMarket, props)
  _app.mount(el)
}
window.renderSceneMarket = function (scopeParam) {
  canonicalizeMarketRoute(scopeParam)
  mount()
}
// Issue #6780：仓库场景作用域已下线。旧深链（#scene-market/repo、?scope=repo）
// 统一收敛到单一场景市场，避免落到空白页。
function canonicalizeMarketRoute(scopeParam) {
  var legacy = false
  var raw = String(scopeParam == null ? '' : scopeParam).trim().toLowerCase()
  if (raw === 'repo' || raw === 'official') {
    legacy = true
  }
  var hash = window.location.hash || ''
  if (/#scene-market\/(repo|official)/i.test(hash)) legacy = true
  var search = window.location.search || ''
  if (/[?&]scope=(repo|official)/i.test(search)) legacy = true
  if (!legacy) return
  try {
    if (window.history && window.history.replaceState) {
      window.history.replaceState({ view: 'scene-market', param: null }, '', '#scene-market')
    }
  } catch (e) {
    /* replaceState 在隐私模式等场景可能抛错，忽略 */
  }
}
function isMissingMarketId(marketId) {
  return marketId === undefined || marketId === null || marketId === '' ||
    String(marketId) === 'undefined' || String(marketId) === 'null'
}
window.renderSceneDetail = function (marketId) {
  // Issue #5002：缺 id 不再 String(undefined) 拼成 "undefined" 发请求；
  // 自愈回退场景市场并把 hash 改写为 #scene-market。
  if (isMissingMarketId(marketId)) {
    if (window.console && console.warn) {
      console.warn('[scene-detail] missing scene id, fallback to scene market', marketId)
    }
    try {
      if (window.history && window.history.replaceState) {
        window.history.replaceState({ view: 'scene-market', param: null }, '', '#scene-market')
      }
    } catch (e) {
      /* replaceState 在隐私模式等场景可能抛错，忽略 */
    }
    if (window.app && window.app.nav) {
      window.app.nav('scene-market')
      return
    }
    if (window.renderSceneMarket) {
      window.renderSceneMarket()
      return
    }
  }
  mount({ initialDetailId: String(marketId) })
}
