import { createApp } from 'vue'
import IssuesView from '../IssuesView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(IssuesView, props || {})
  _app.mount(el)
}
window.renderTasks = function (param) {
  mount({ initialParam: param === undefined ? null : param })
}
