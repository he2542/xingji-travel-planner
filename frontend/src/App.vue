<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref } from 'vue'
import { useRoute } from 'vue-router'
import { Compass, Plus, History, ArrowUpRight, Waypoints, PanelLeftClose, Menu } from 'lucide-vue-next'
import { useTasks } from './stores/tasks'
import { statusText } from './api/client'
import { localLabEnabled } from './evaluation/local'
const tasks=useTasks(), route=useRoute(), open=ref(false), historyError=ref('')
const navigationError=ref(false)
const showNavigationError=()=>{navigationError.value=true}
const reload=()=>window.location.reload()
onMounted(()=>window.addEventListener('xingji:navigation-error',showNavigationError))
onBeforeUnmount(()=>window.removeEventListener('xingji:navigation-error',showNavigationError))
onMounted(()=>{if(!window.location.pathname.replace(/\/$/,'').endsWith('/lab'))tasks.refresh().catch(()=>historyError.value='历史暂未连接')})
</script>
<template>
  <div class="shell">
    <button class="mobile-menu icon-button" aria-label="打开导航" @click="open=!open"><Menu :size="20"/></button>
    <aside class="sidebar" :class="{open}">
      <RouterLink to="/" class="brand" @click="open=false"><span class="brand-mark"><Compass :size="27"/></span><span>行迹<small>XINGJI</small></span></RouterLink>
      <div class="side-caption">让每一步协作，都有迹可循。</div>
      <RouterLink to="/" class="new-trip" @click="open=false"><Plus :size="18"/> 开启新旅程 <span>↗</span></RouterLink>
      <RouterLink v-if="localLabEnabled" to="/lab" class="new-trip" @click="open=false">本地对照实验 ↗</RouterLink>
      <div class="nav-label"><History :size="14"/> 旅程档案 <span>{{tasks.total.toString().padStart(2,'0')}}</span></div>
      <div class="history-list">
        <RouterLink v-for="task in tasks.items" :key="task.id" :to="`/tasks/${task.id}`" class="history-item" :class="{active:route.params.id===task.id}" @click="open=false">
          <span class="history-dot" :class="task.status"></span><div><strong>{{task.request.destination}}的旅程</strong><small>{{task.request.start_date}} <span>· {{statusText[task.status]}}</span></small></div><ArrowUpRight :size="14"/>
        </RouterLink>
        <p v-if="!tasks.items.length" class="history-empty">{{historyError||'旅程会在这里留下足迹。'}}</p>
      </div>
      <div class="side-bottom"><Waypoints :size="24"/><strong>不止抵达，也看见过程。</strong><p>观察协作 · 追溯依据 · 回放旅程</p><span class="version">行迹工作台 <span>V 1.0</span></span></div>
      <button v-if="open" class="close-nav icon-button" aria-label="关闭导航" @click="open=false"><PanelLeftClose :size="20"/></button>
    </aside>
    <div v-if="open" class="nav-backdrop" @click="open=false"></div>
    <main class="main"><header class="topbar"><span>工作空间 <span class="slash">/</span> {{route.params.id?'旅程协作':'新的可能'}}</span><div class="top-sign"><span class="small-dot"></span> 多 Agent 协作旅行工作台</div></header><div v-if="navigationError" class="error-banner" role="alert">页面资源加载中断，已保存的旅程仍可保留。<button class="text-button" @click="reload">重新加载页面</button></div><RouterView/></main>
  </div>
</template>
