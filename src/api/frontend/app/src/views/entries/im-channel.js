import { createApp } from 'vue'
import ImChannel from '../ImChannel.vue'

window.renderImChannel = function () {
  const el = document.getElementById('pageContent')
  if (!el) return
  createApp(ImChannel).mount(el)
}
