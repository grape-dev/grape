import { createApp } from 'vue'
import SkillsView from '../SkillsView.vue'

let _app = null
function mount(props) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(SkillsView, props || {})
  _app.mount(el)
}
window.renderSkills = function () {
  mount()
}
window.renderSkillDetail = function (d) {
  mount({ initialDetail: d })
}
