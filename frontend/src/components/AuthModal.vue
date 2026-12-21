<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { X } from 'lucide-vue-next'
import { ApiError } from '../api/client'
import { useAuth } from '../stores/auth'

const auth=useAuth(), dialog=ref<HTMLDialogElement>()
const email=ref(''), password=ref(''), username=ref(''), code=ref('')
const expanded=ref(false), error=ref(''), busy=ref(false)
const registering=computed(()=>auth.modalMode==='register')
const activating=computed(()=>auth.modalMode==='activate')
const title=computed(()=>activating.value?'激活真实生成':registering.value?'注册':'登录')
onMounted(()=>dialog.value?.showModal())

function switchMode(){
  auth.modalMode=registering.value?'login':'register'
  error.value=''
  password.value=''
  code.value=''
}
async function submit(){
  if(busy.value)return
  busy.value=true
  error.value=''
  try{
    if(activating.value)await auth.activateLive(code.value)
    else if(registering.value)await auth.register(email.value,password.value,username.value,code.value)
    else await auth.login(email.value,password.value)
  }catch(e){
    if(e instanceof ApiError){
      if(e.status===401 && activating.value){
        auth.expire()
        void auth.openAuth('login','会话已过期，请重新登录')
        return
      }
      const tips:Record<number,string>={
        400:'邀请码无效，请核对后重试',401:'邮箱或密码错误，请重新输入',
        409:'该邮箱已注册，请直接登录',422:activating.value?'请检查邀请码格式':'请检查邮箱和密码格式，注册密码需至少 8 位且不能全为空格',
        429:'操作过于频繁，请稍后再试',
      }
      error.value=tips[e.status]||e.message
    }else error.value='暂时无法连接服务，请稍后再试'
  }finally{busy.value=false}
}
</script>
<template>
  <dialog ref="dialog" class="account-dialog auth-modal" role="dialog" aria-modal="true" aria-labelledby="auth-title"
    @cancel.prevent="auth.closeAuth()" @click.self="auth.closeAuth()">
    <form class="card" @submit.prevent="submit">
      <div class="section-heading">
        <div><span class="eyebrow muted">XINGJI · 行迹</span><h2 id="auth-title">{{title}}</h2></div>
        <button type="button" class="icon-button" aria-label="关闭" @click="auth.closeAuth()"><X :size="18"/></button>
      </div>
      <p v-if="auth.modalReason" class="account-note">{{auth.modalReason}}</p>
      <template v-if="!activating">
        <label class="field"><span>邮箱</span><input v-model.trim="email" type="email" required maxlength="254" autocomplete="username" autofocus></label>
        <label class="field"><span>密码</span><input v-model="password" type="password" required maxlength="128"
          :minlength="registering?8:1" :placeholder="registering?'至少 8 位':''" :autocomplete="registering?'new-password':'current-password'"></label>
        <label v-if="registering" class="field"><span>昵称（可选）</span><input v-model.trim="username" maxlength="40" autocomplete="nickname"></label>
      </template>
      <label v-if="activating || (registering && (auth.inviteCodeEnabled || expanded))" class="field">
        <span>邀请码{{activating?'':'（可选）'}}</span>
        <input v-model.trim="code" :required="activating" :autofocus="activating" maxlength="128" autocomplete="off">
      </label>
      <button v-else-if="registering" class="text-button" type="button" @click="expanded=true">我有邀请码</button>
      <p v-if="error" class="error-banner" role="alert">{{error}}</p>
      <button class="primary" :disabled="busy">{{busy?'正在处理…':title}}</button>
      <button v-if="!activating" type="button" class="text-button" :disabled="busy" @click="switchMode">
        {{registering?'已有账号，去登录':'还没有账号？去注册'}}
      </button>
    </form>
  </dialog>
</template>
