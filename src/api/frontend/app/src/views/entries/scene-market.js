import { createApp } from 'vue'
import SceneMarket from '../SceneMarket.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(SceneMarket, props)
  _app.mount(el)
}
window.renderSceneMarket = function (scopeParam) {
  canonicalizeMarketRoute(scopeParam)
  mount()
}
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
  }
}
function isMissingMarketId(marketId) {
  return marketId === undefined || marketId === null || marketId === '' ||
    String(marketId) === 'undefined' || String(marketId) === 'null'
}
window.renderSceneDetail = function (marketId) {
  if (isMissingMarketId(marketId)) {
    if (window.console && console.warn) {
      console.warn('[scene-detail] missing scene id, fallback to scene market', marketId)
    }
    try {
      if (window.history && window.history.replaceState) {
        window.history.replaceState({ view: 'scene-market', param: null }, '', '#scene-market')
      }
    } catch (e) {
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
