<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { RefreshCw, X } from 'lucide-vue-next'
import { api, ApiError, type AdminUserPage, type AdminUserUpdateRequest, type AdminUserView } from '../api/client'
import { useAuth } from '../stores/auth'

const auth=useAuth(), dialog=ref<HTMLDialogElement>()
const users=ref<AdminUserView[]>([]), busy=ref(false), error=ref('')
const switches={can_live:'真实生成',is_active:'账号启用'}
onMounted(()=>{
  dialog.value?.showModal()
  void refresh()
})
async function request(action:()=>Promise<void>){
  if(busy.value || auth.user?.role!=='admin')return
  busy.value=true
  error.value=''
  try{await action()}catch(e){
    if(e instanceof ApiError && e.status===401){
      auth.expire()
      void auth.openAuth('login','会话已过期，请重新登录')
    }else error.value=e instanceof ApiError?e.message:'操作失败，请检查网络后重试'
  }finally{busy.value=false}
}
function refresh(){
  return request(async()=>{
    const result=await api<AdminUserPage>('/admin/users')
    users.value=result.items
  })
}
function toggle(user:AdminUserView,key:keyof typeof switches){
  if(key==='is_active' && user.id===auth.user?.id)return
  return request(async()=>{
    const body:AdminUserUpdateRequest={[key]:!user[key]}
    const updated=await api<AdminUserView>('/admin/users/'+user.id,{method:'PATCH',body:JSON.stringify(body)})
    Object.assign(user,updated)
    if(auth.user?.id===updated.id)auth.user.can_live=updated.can_live
  })
}
</script>
<template>
  <dialog ref="dialog" class="account-dialog admin-modal" role="dialog" aria-modal="true" aria-labelledby="admin-title"
    @cancel.prevent="auth.adminOpen=false" @click.self="auth.adminOpen=false">
    <section class="card">
      <div class="section-heading">
        <div><span class="eyebrow muted">XINGJI · {{users.length}} 人</span><h2 id="admin-title">用户管理</h2></div>
        <button class="secondary small" :disabled="busy" @click="refresh"><RefreshCw :size="14"/>刷新</button>
        <button class="icon-button" aria-label="关闭" @click="auth.adminOpen=false"><X :size="18"/></button>
      </div>
      <p v-if="error" class="error-banner" role="alert">{{error}}</p>
      <p v-if="!users.length && !error" role="status">{{busy?'正在读取用户…':'暂无用户'}}</p>
      <article v-for="user in users" :key="user.id" class="admin-row" :aria-label="user.email">
        <div class="admin-profile"><strong>{{user.username}}</strong>
          <span class="role-pill">{{user.role==='admin'?'管理员':'普通用户'}}</span>
          <small>{{user.email}}</small>
        </div>
        <div>历史任务<strong>{{user.task_count}}</strong></div>
        <div>今日真实生成<strong>{{user.live_today_count}}</strong></div>
        <div v-for="(label,key) in switches" :key="key">
          <button role="switch" class="account-switch" :aria-checked="user[key]"
            :disabled="busy || (key==='is_active' && user.id===auth.user?.id)" @click="toggle(user,key)">
            {{label}}<span aria-hidden="true"></span>
          </button>
          <small v-if="key==='is_active' && user.id===auth.user?.id">不能禁用自己</small>
        </div>
      </article>
    </section>
  </dialog>
</template>
