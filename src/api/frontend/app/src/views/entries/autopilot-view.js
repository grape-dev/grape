;(function () {
  ;['bridge.css', 'ag-ui.css', 'viewcss/autopilot-view.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=744fab99'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import AutopilotView from '../AutopilotView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(AutopilotView, props || {})
  _app.mount(el)
}
window.renderAutopilot = function () {
  mount()
}
window.renderAutopilotDetail = function (id) {
  mount({ initialDetailId: id })
}
