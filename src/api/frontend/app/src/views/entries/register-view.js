import { createApp } from 'vue'
import RegisterView from '../RegisterView.vue'

const el = document.getElementById('registerVueHost')
if (el) {
  createApp(RegisterView).mount(el)
}