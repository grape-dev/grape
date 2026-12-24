import { createRouter, createWebHistory } from 'vue-router'
import BetaApply from '@/pages/BetaApply.vue'

const router = createRouter({
  history: createWebHistory('/static-vue/'),
  routes: [
    { path: '/', redirect: '/beta-apply' },
    { path: '/beta-apply', component: BetaApply },
    { path: '/:pathMatch(.*)*', redirect: '/beta-apply' },
  ],
})

export default router
