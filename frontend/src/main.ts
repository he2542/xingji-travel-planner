import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import './style.css'
const router = createRouter({history:createWebHistory(import.meta.env.BASE_URL),routes:[{path:'/',component:()=>import('./views/CreateView.vue')},{path:'/tasks/:id',component:()=>import('./views/TaskView.vue')}]})
createApp(App).use(createPinia()).use(router).mount('#app')
