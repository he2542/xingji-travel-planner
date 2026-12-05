import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import CreateView from './views/CreateView.vue'
import { recoverNavigation } from './api/navigation'
import { localLabEnabled } from './evaluation/local'
import './style.css'
const router = createRouter({history:createWebHistory(import.meta.env.BASE_URL),routes:[{path:'/',component:CreateView},{path:'/tasks/:id',component:()=>import('./views/TaskView.vue')}]})
if(localLabEnabled)router.addRoute({path:'/lab',component:()=>import('./views/EvaluationView.vue')})
router.onError((error,to)=>{if(!recoverNavigation(error,to.fullPath))window.dispatchEvent(new CustomEvent('xingji:navigation-error'))})
createApp(App).use(createPinia()).use(router).mount('#app')
