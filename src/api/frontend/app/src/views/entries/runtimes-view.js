;(function () {
  ;['bridge.css', 'ag-ui.css', 'viewcss/runtimes-view.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=8a0e6bec'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import RuntimesView from '../RuntimesView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(RuntimesView, props || {})
  _app.mount(el)
}
window.renderRuntimes = function () {
  mount()
}
window.renderRuntimesLegacy = window.renderRuntimes
