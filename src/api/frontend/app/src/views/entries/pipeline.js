import { createApp } from 'vue'
import Pipeline from '../Pipeline.vue'

let _app = null
window.renderPipeline = function (data, focusIssueNum, focusStage) {
  const el = document.getElementById('pageContent')
  if (!el) return
  if (_app) { try { _app.unmount() } catch (e) {  } _app = null }
  el.innerHTML = ''
  _app = createApp(Pipeline, { data })
  const vm = _app.mount(el)
  if (focusIssueNum && vm.focus) vm.focus(focusIssueNum, focusStage)
}
