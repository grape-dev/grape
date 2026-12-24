import { createApp } from 'vue'
import AdminView from '../AdminView.vue'

const el = document.getElementById('adminVueHost')
if (el) {
  createApp(AdminView).mount(el)
}
