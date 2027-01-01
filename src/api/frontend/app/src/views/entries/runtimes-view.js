import { createApp } from 'vue'
import RuntimesView from '../RuntimesView.vue'
import { resolveRuntimesEntryProps } from '../runtime-tab-url.js'

// Batch 11 (runtimes): legacy shell contract —
//   renderRuntimes(data?) : app.js nav('runtimes') 调 _loadRuntimesData()；无参调用=组件自加载
// Batch 11 note: the typeof-guarded bridge for old dashboard.js was retired in
// batch 12 — DashboardView.vue owns its scene-tags cache internally.
let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) { /* 未挂载/已卸载则忽略 */ } _app = null }
  el.innerHTML = ''
  _app = createApp(RuntimesView, props || {})
  _app.mount(el)
}
window.renderRuntimes = function (tab) {
  mount(resolveRuntimesEntryProps(tab, window.location.hash))
}
window.renderRuntimesLegacy = window.renderRuntimes
