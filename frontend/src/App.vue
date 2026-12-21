<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref, watch, computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Compass, Plus, History, ArrowUpRight, Waypoints, PanelLeftClose, Menu } from 'lucide-vue-next'
import AuthModal from './components/AuthModal.vue'
import AdminUsersModal from './components/AdminUsersModal.vue'
import { useAuth } from './stores/auth'
import { useTasks } from './stores/tasks'
import { statusText } from './api/client'
import { localLabEnabled } from './evaluation/local'
const tasks=useTasks(), route=useRoute(), open=ref(false), auth=useAuth(), router=useRouter()
const labLink=localLabEnabled?{path:'/lab',label:'本地对照实验 ↗'}:null
const lab=computed(()=>localLabEnabled && /^\/lab\/?$/.test(route.path))
const logoutError=ref(''), leaving=ref(false)
async function logout(){
  leaving.value=true
  logoutError.value=''
  try{await auth.logout()}catch{logoutError.value='退出失败，请检查网络后重试'}
  finally{leaving.value=false}
}
const navigationError=ref(false)
const showNavigationError=()=>{navigationError.value=true}
const reload=()=>window.location.reload()
onMounted(()=>window.addEventListener('xingji:navigation-error',showNavigationError))
onBeforeUnmount(()=>window.removeEventListener('xingji:navigation-error',showNavigationError))
async function initialize(){
  if(lab.value || auth.loaded)return
  await auth.load()
  if(!lab.value)await auth.refreshTasks()
}
onMounted(async()=>{await router.isReady();await initialize()})
watch(lab,active=>{if(!active)void initialize()})
</script>
<template>
  <div class="shell">
    <button class="mobile-menu icon-button" aria-label="打开导航" @click="open=!open"><Menu :size="20"/></button>
    <aside class="sidebar" :class="{open}">
      <RouterLink to="/" class="brand" @click="open=false"><span class="brand-mark"><Compass :size="27"/></span><span>行迹<small>XINGJI</small></span></RouterLink>
      <div class="side-caption">让每一步协作，都有迹可循。</div>
      <RouterLink to="/" class="new-trip" @click="open=false"><Plus :size="18"/> 开启新旅程 <span>↗</span></RouterLink>
      <RouterLink v-if="labLink" :to="labLink.path" class="new-trip" @click="open=false">{{labLink.label}}</RouterLink>
      <template v-if="!lab">
      <div class="nav-label"><History :size="14"/> 旅程档案 <span v-if="auth.user">{{tasks.total.toString().padStart(2,'0')}}</span></div>
      <div v-if="auth.user" class="history-list">
        <RouterLink v-for="task in tasks.items" :key="task.id" :to="`/tasks/${task.id}`" class="history-item" :class="{active:route.params.id===task.id}" @click="open=false">
          <span class="history-dot" :class="task.status"></span><div><strong>{{task.request.destination}}的旅程</strong><small>{{task.request.start_date}} <span>· {{statusText[task.status]}}</span></small></div><ArrowUpRight :size="14"/>
        </RouterLink>
        <p v-if="!tasks.items.length" class="history-empty">{{tasks.historyError||'旅程会在这里留下足迹。'}}</p>
      </div>
      <div v-else-if="auth.loaded" class="history-list history-login">
        <p class="history-empty">登录后查看并保存你的旅程档案</p>
        <button class="text-button" @click="open=false;auth.openAuth()">立即登录</button>
      </div>
      </template>
      <div class="side-bottom"><Waypoints :size="24"/><strong>不止抵达，也看见过程。</strong><p>观察协作 · 追溯依据 · 回放旅程</p><span class="version">行迹工作台 <span>V 1.0</span></span></div>
      <button v-if="open" class="close-nav icon-button" aria-label="关闭导航" @click="open=false"><PanelLeftClose :size="20"/></button>
    </aside>
    <div v-if="open" class="nav-backdrop" @click="open=false"></div>
    <AuthModal v-if="auth.modalOpen"/>
    <AdminUsersModal v-if="auth.adminOpen && auth.user?.role==='admin'"/>
    <main class="main"><header class="topbar"><span>工作空间 <span class="slash">/</span> {{route.params.id?'旅程协作':'新的可能'}}</span>
      <div v-if="!lab && auth.loaded" class="topbar-user">
        <template v-if="auth.user">
          <strong :title="auth.user.email">{{auth.user.username}}</strong>
          <span class="role-pill">{{auth.user.role==='admin'?'管理员':auth.user.can_live?'真实生成':'演示体验'}}</span>
          <button v-if="!auth.user.can_live && auth.inviteCodeEnabled" class="text-button" @click="auth.openAuth('activate')">邀请码激活</button>
          <button v-if="auth.user.role==='admin'" class="secondary small" @click="auth.adminOpen=true">用户管理</button>
          <button class="text-button" :disabled="leaving" @click="logout">退出</button>
        </template>
        <template v-else>
          <button class="text-button" @click="auth.openAuth()">登录</button>
          <button class="primary small" @click="auth.openAuth('register')">注册</button>
        </template>
      </div>
    </header>
    <p v-if="auth.loadError || logoutError" class="error-banner" role="alert">{{logoutError || auth.loadError}}</p>
    <div v-if="navigationError" class="error-banner" role="alert">页面资源加载中断，已保存的旅程仍可保留。<button class="text-button" @click="reload">重新加载页面</button></div><RouterView/></main>
  </div>
</template>
