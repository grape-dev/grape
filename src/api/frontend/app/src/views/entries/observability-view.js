import { createApp } from 'vue'
import ObservabilityView from '../ObservabilityView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(ObservabilityView, props || {})
  _app.mount(el)
}
window.renderObservability = function (section) {
  mount({ initialSection: section || 'overview' })
}
