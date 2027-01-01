// Login page entry (Vue line): mounts LoginView over #loginVueHost inside the shell document.
// The shell keeps the document skeleton (theme guards, sidebar/main containers, app.js) and
// this chunk only owns the auth card, so the legacy global contract (window.app / I18N / API)
// stays in charge of the login behaviour (pwdLogin, oauthLogin, validation, toasts).
import { createApp } from 'vue'
import LoginView from '../LoginView.vue'

const el = document.getElementById('loginVueHost')
if (el) {
  createApp(LoginView).mount(el)
}