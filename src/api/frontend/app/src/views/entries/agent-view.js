import { createApp } from 'vue'
import AgentView from '../AgentView.vue'

window.renderAgent = function (name, data) {
  const el = document.getElementById('pageContent')
  if (!el) return
  createApp(AgentView, { name, data }).mount(el)
}
window.refreshVodOnboard = function () {
  const repo = globalThis.app && globalThis.app.currentRepo ? globalThis.app.currentRepo() : null
  if (!repo) return
  globalThis.API.get('/agents/vod/' + repo.owner + '/' + repo.name).catch(function () {})
}
