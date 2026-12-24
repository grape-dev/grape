;(function () {
  ;['bridge.css', 'ag-ui.css', 'viewcss/dashboard-view.css'].forEach(function (f) {
    var link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = '/static-vue/assets/' + f + '?v=700dc881'
    document.head.appendChild(link)
  })
})()
import { createApp } from 'vue'
import DashboardView from '../DashboardView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(DashboardView, props || {})
  _app.mount(el)
}
window.renderDashboard = function (data) {
  mount({ initialData: data })
}
window.renderSceneDetailLocal = function (sceneId) {
  mount({ initialDetailId: sceneId })
}
