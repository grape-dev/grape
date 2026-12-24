import { createApp } from 'vue'
import PluginMarketView from '../PluginMarketView.vue'
import { pluginsEnabled } from '@/lib/features'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(PluginMarketView, props || {})
  _app.mount(el)
}
function normalizePluginName(param) {
  if (param === undefined || param === null) return ''
  const name = String(param).trim()
  if (!name || name === 'undefined' || name === 'null') return ''
  return name
}
window.renderPlugins = function (param) {
  if (!pluginsEnabled()) {
    if (window.app && typeof window.app.nav === 'function') window.app.nav('dash')
    return
  }
  mount({ initialPluginName: normalizePluginName(param) })
}
