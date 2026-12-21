<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { X } from 'lucide-vue-next'
import { ApiError } from '../api/client'
import { useAuth } from '../stores/auth'

const auth=useAuth(), dialog=ref<HTMLDialogElement>()
const emailInput=ref<HTMLInputElement>()
const email=ref(''), password=ref(''), username=ref(''), inviteCode=ref('')
const verificationCode=ref(''), devCode=ref(''), codeLogin=ref(false)
const sending=ref(false), sent=ref(false), remaining=ref(0)
const expanded=ref(false), error=ref(''), busy=ref(false)
const registering=computed(()=>auth.modalMode==='register')
const activating=computed(()=>auth.modalMode==='activate')
const needsCode=computed(()=>auth.emailCodeEnabled && !activating.value && (registering.value || codeLogin.value))
const title=computed(()=>activating.value?'激活真实生成':registering.value?'注册':'登录')
onMounted(()=>dialog.value?.showModal())

let timer:number|undefined
let sendRevision=0
function resetCode(){
  // Ignore responses for an earlier email, purpose or closed dialog.
  sendRevision++
  window.clearInterval(timer)
  remaining.value=0
  sending.value=sent.value=false
  verificationCode.value=devCode.value=error.value=''
}
watch([email,()=>auth.modalMode,codeLogin],resetCode)
onBeforeUnmount(resetCode)

function startCooldown(seconds:number){
  if(seconds<=0)return
  const deadline=Date.now()+seconds*1000
  remaining.value=seconds
  timer=window.setInterval(()=>{
    remaining.value=Math.max(0,Math.ceil((deadline-Date.now())/1000))
    if(!remaining.value)window.clearInterval(timer)
  },1000)
}
async function sendCode(){
  if(sending.value || busy.value || remaining.value || !emailInput.value?.reportValidity())return
  resetCode()
  const current=sendRevision
  sending.value=true
  try{
    const result=await auth.sendCode(email.value,registering.value?'register':'login')
    if(current!==sendRevision)return
    sent.value=true
    devCode.value=result.dev_code??''
    startCooldown(result.cooldown_seconds??auth.emailCodeCooldown)
  }catch(e){
    if(current!==sendRevision)return
    error.value=e instanceof ApiError?e.message:'暂时无法连接服务，请稍后再试'
    if(e instanceof ApiError && e.retryAfter)startCooldown(e.retryAfter)
  }finally{
    if(current===sendRevision)sending.value=false
  }
}
function switchMode(){
  auth.modalMode=registering.value?'login':'register'
  codeLogin.value=false
  password.value=''
  inviteCode.value=''
}
async function submit(){
  if(busy.value || sending.value)return
  busy.value=true
  error.value=''
  try{
    if(activating.value)await auth.activateLive(inviteCode.value)
    else if(registering.value)await auth.register(email.value,password.value,username.value,inviteCode.value,verificationCode.value)
    else if(needsCode.value)await auth.loginWithCode(email.value,verificationCode.value)
    else await auth.login(email.value,password.value)
  }catch(e){
    if(e instanceof ApiError){
      if(e.status===401 && activating.value){
        auth.expire()
        void auth.openAuth('login','会话已过期，请重新登录')
        return
      }
      const tips:Record<number,string>={
        400:needsCode.value?e.message:'邀请码无效，请核对后重试',
        401:needsCode.value?e.message:'邮箱或密码错误，请重新输入',
        409:'该邮箱已注册，请直接登录',
        422:activating.value?'请检查邀请码格式':codeLogin.value?'请检查邮箱和 6 位验证码格式':'请检查邮箱、名字和密码格式，注册密码需至少 8 位且不能全为空格',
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
        <div v-if="auth.modalMode==='login' && auth.emailCodeEnabled" class="mode-switch" role="group" aria-label="登录方式">
          <button type="button" :class="{selected:!codeLogin}" :aria-pressed="!codeLogin" :disabled="busy" @click="codeLogin=false">密码登录</button>
          <button type="button" :class="{selected:codeLogin}" :aria-pressed="codeLogin" :disabled="busy" @click="codeLogin=true">验证码登录</button>
        </div>
        <label class="field"><span>邮箱</span><input ref="emailInput" v-model.trim="email" type="email" required maxlength="254" autocomplete="username" autofocus></label>
        <div v-if="needsCode" class="field">
          <label for="auth-verification-code">邮箱验证码</label>
          <div class="email-code-row">
            <input id="auth-verification-code" v-model.trim="verificationCode" inputmode="numeric" autocomplete="one-time-code"
              required maxlength="6" pattern="[0-9]{6}" placeholder="6 位数字">
            <button type="button" class="secondary" :disabled="sending || busy || remaining>0" @click="sendCode">
              {{sending?'发送中…':remaining?remaining+'s 后重发':'获取验证码'}}
            </button>
          </div>
          <p v-if="sent" class="email-code-status" role="status">
            <template v-if="devCode">本地开发测试验证码：<strong>{{devCode}}</strong><span>（仅开发模式回显）</span></template>
            <template v-else>验证码已发送，请查收邮件。</template>
          </p>
        </div>
        <label v-if="!codeLogin" class="field"><span>密码</span><input v-model="password" type="password" required maxlength="128"
          :minlength="registering?8:1" :placeholder="registering?'至少 8 位':''" :autocomplete="registering?'new-password':'current-password'"></label>
        <label v-if="registering" class="field"><span>名字</span><input v-model.trim="username" required maxlength="40" placeholder="请输入你的名字或昵称" autocomplete="nickname"></label>
      </template>
      <label v-if="activating || (registering && (auth.inviteCodeEnabled || expanded))" class="field">
        <span>邀请码{{activating?'':'（可选）'}}</span>
        <input v-model.trim="inviteCode" :required="activating" :autofocus="activating" maxlength="128" autocomplete="off">
      </label>
      <button v-else-if="registering" class="text-button" type="button" @click="expanded=true">我有邀请码</button>
      <p v-if="error" class="error-banner" role="alert">{{error}}</p>
      <button class="primary" :disabled="busy || sending">{{busy?'正在处理…':title}}</button>
      <button v-if="!activating" type="button" class="text-button" :disabled="busy" @click="switchMode">
        {{registering?'已有账号，去登录':'还没有账号？去注册'}}
      </button>
    </form>
  </dialog>
</template>
