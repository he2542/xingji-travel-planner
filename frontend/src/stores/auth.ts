import { defineStore } from 'pinia'
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, ApiError, type UserView, type AuthSessionView, type LoginRequest,
  type RegisterRequest, type ActivateLiveRequest, type SendCodeRequest,
  type SendCodeResponse, type CodeLoginRequest } from '../api/client'
import { useTasks } from './tasks'

type Mode = 'login' | 'register' | 'activate'
type Readiness = {live_ready:boolean, invite_code_enabled:boolean,
  email_code_enabled?:boolean, email_code_cooldown_seconds?:number}

export const useAuth = defineStore('auth',()=>{
  const tasks=useTasks(), router=useRouter()
  const user=ref<UserView|null>(null), loaded=ref(false)
  const inviteCodeEnabled=ref(false), liveReady=ref(false), loadError=ref('')
  const emailCodeEnabled=ref(false), emailCodeCooldown=ref(60)
  const modalOpen=ref(false), modalMode=ref<Mode>('login'), modalReason=ref('')
  const adminOpen=ref(false)
  let resolveModal:((success:boolean)=>void)|undefined
  let pendingRequest:AbortController|undefined
  let revision=0

  async function load(){
    const current=++revision
    const [session,ready]=await Promise.allSettled([
      api<AuthSessionView>('/auth/me'), api<Readiness>('/readiness'),
    ])
    if(current!==revision)return
    loadError.value=''
    if(ready.status==='fulfilled'){
      liveReady.value=ready.value.live_ready
      inviteCodeEnabled.value=ready.value.invite_code_enabled
      emailCodeEnabled.value=ready.value.email_code_enabled??false
      emailCodeCooldown.value=ready.value.email_code_cooldown_seconds??60
    }else loadError.value='服务暂未连接，请稍后重试'
    if(session.status==='fulfilled'){
      user.value=session.value.authenticated?session.value.user??null:null
    }else{
      user.value=null
      if(!(session.reason instanceof ApiError && session.reason.status===401))
        loadError.value='无法获取登录状态，请刷新页面重试'
    }
    loaded.value=true
  }

  function closeAuth(success=false){
    pendingRequest?.abort()
    pendingRequest=undefined
    modalOpen.value=false
    resolveModal?.(success)
    resolveModal=undefined
  }
  function openAuth(mode:Mode='login',reason=''):Promise<boolean>{
    if(mode==='activate' && (!user.value || user.value.can_live || !inviteCodeEnabled.value))
      return Promise.resolve(false)
    closeAuth()
    modalMode.value=mode
    modalReason.value=reason
    modalOpen.value=true
    return new Promise(resolve=>{resolveModal=resolve})
  }
  function expire(){
    revision++
    user.value=null
    adminOpen.value=false
    tasks.clear()
    closeAuth()
  }
  async function refreshTasks(){
    if(user.value && await tasks.refresh()===false)expire()
  }
  async function submitAccount(path:string,body:LoginRequest|CodeLoginRequest|RegisterRequest|ActivateLiveRequest){
    const controller=new AbortController()
    pendingRequest=controller
    const account=await api<UserView>(path,{method:'POST',body:JSON.stringify(body),signal:controller.signal})
    if(controller.signal.aborted)return
    if(path==='/auth/activate-live'){
      user.value=account
      closeAuth(true)
      return
    }
    revision++
    tasks.clear()
    user.value=account
    loaded.value=true
    await refreshTasks()
    if(!controller.signal.aborted && user.value)closeAuth(true)
  }
  function login(email:string,password:string){
    return submitAccount('/auth/login',{email,password})
  }
  function sendCode(email:string,purpose:SendCodeRequest['purpose']):Promise<SendCodeResponse>{
    const body:SendCodeRequest={email,purpose}
    return api('/auth/send-code',{method:'POST',body:JSON.stringify(body)})
  }
  function loginWithCode(email:string,verification_code:string){
    return submitAccount('/auth/login-code',{email,verification_code})
  }
  function register(email:string,password:string,username='',inviteCode='',verificationCode=''){
    return submitAccount('/auth/register',{email,password,username,invite_code:inviteCode,verification_code:verificationCode})
  }
  function activateLive(inviteCode:string){
    return submitAccount('/auth/activate-live',{invite_code:inviteCode})
  }
  async function logout(){
    try{
      await api('/auth/logout',{method:'POST'})
    }catch(e){
      if(!(e instanceof ApiError && e.status===401))throw e
    }
    expire()
    if(router.currentRoute.value.params.id)await router.replace('/')
  }
  return {user,loaded,inviteCodeEnabled,emailCodeEnabled,emailCodeCooldown,liveReady,loadError,modalOpen,modalMode,modalReason,
    adminOpen,load,refreshTasks,openAuth,closeAuth,login,sendCode,loginWithCode,register,activateLive,logout,expire}
})
