<script setup lang="ts">
import { ref, reactive, computed, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowUpRight, Sparkles, ArrowRight, MapPin, CalendarDays, Users, Wallet, Route, CloudSun, Check, ScanLine, ChevronRight, LoaderCircle } from 'lucide-vue-next'
import { useAuth } from '../stores/auth'
import { api, ApiError } from '../api/client'
import { isAssetError } from '../api/navigation'
import type { TravelRequest, Task } from '../api/client'
const router=useRouter()
const start=new Date();start.setDate(start.getDate()+7)
const end=new Date(start);end.setDate(end.getDate()+2)
const form=reactive<TravelRequest>({destination:'杭州',start_date:start.toISOString().slice(0,10),end_date:end.toISOString().slice(0,10),group_size:2,budget_total:3000,currency:'CNY',interests:['文化','美食'],dietary_restrictions:'',activity_level:'适中',transportation_preference:'公共交通',accommodation_preference:'舒适酒店',special_requirements:'',mode:'demo'})
const auth=useAuth(), busy=ref(false), parsing=ref(false), error=ref(''), parseText=ref(''), parseInfo=ref('')
let submissionKey=crypto.randomUUID(), previousPayload=''
const restricted=computed(()=>form.mode==='live' && auth.user && !auth.user.can_live)
const permissionNote='当前账号默认可使用演示体验，真实生成需邀请码或管理员开通'
watch(()=>form.mode,()=>{error.value=''})
watch(()=>auth.user?.can_live,enabled=>{if(enabled)error.value=''})

function toggle(s:string){form.interests ||= [];form.interests=form.interests.includes(s)?form.interests.filter(v=>v!==s):[...form.interests,s]}
async function run(kind:'create'|'parse',operation:()=>Promise<void>){
  if(busy.value || parsing.value)return
  const working=kind==='create'?busy:parsing
  working.value=true
  error.value=''
  try{
    let reason=kind==='create'?'请先登录或注册后再创建旅程':'请先登录或注册后再整理需求'
    for(let attempt=0;attempt<2;attempt++){
      if(!auth.user && !await auth.openAuth('login',reason))return
      if(restricted.value){error.value=permissionNote;return}
      try{
        await operation()
        return
      }catch(e){
        if(!(e instanceof ApiError && e.status===401))throw e
        auth.expire()
        reason='会话已失效，请重新登录'
      }
    }
    error.value='登录状态已失效，请重新登录后再试'
    void auth.openAuth('login',error.value)
  }catch(e){
    if(e instanceof ApiError && e.status===403 && form.mode==='live' && auth.user && !e.message.includes('来源')){
      auth.user.can_live=false
      error.value=permissionNote
    }else error.value=isAssetError(e)?'任务已创建，但任务页面加载中断。正在恢复，也可从左侧旅程档案重新打开，无需再次生成。':(e as Error).message
  }finally{working.value=false}
}
function parse(){
  if(!parseText.value.trim())return
  const body=JSON.stringify({message:parseText.value,mode:form.mode})
  return run('parse',async()=>{
    const data=await api<{extracted:Partial<TravelRequest>,missing:string[],message:string}>('/requirements/parse',{method:'POST',body})
    Object.assign(form,data.extracted)
    const names:Record<string,string>={destination:'目的地',start_date:'出发日期',end_date:'返回日期',group_size:'人数',budget_total:'总预算'}
    parseInfo.value=data.message+(data.missing.length?' 请补充：'+data.missing.map(k=>names[k]||'旅行信息').join('、'):'')
  })
}
function submit(){
  const payload=JSON.stringify(form)
  if(payload!==previousPayload){submissionKey=crypto.randomUUID();previousPayload=payload}
  return run('create',async()=>{
    const task=await api<Task>('/tasks',{method:'POST',headers:{'Idempotency-Key':submissionKey},body:payload})
    await auth.refreshTasks()
    if(auth.user)await router.push('/tasks/'+task.id)
  })
}
</script>
<template>
  <div class="page create-page">
    <section class="intro"><div class="eyebrow"><span></span> THE JOURNEY, UNFOLDED</div><h1>一场好旅行，<br>从<span>看见每一步</span>开始。</h1><p>把目的地交给行迹。看 Agent 如何检索、协作与取舍，<br class="desktop-only">让旅行计划的每一条建议，都有来处。</p><div class="intro-index">01 <span>需求</span><i></i> 02 <span>协作</span><i></i> 03 <span>行程</span></div><div class="contour-art" aria-hidden="true"><div></div><div></div><div></div><div></div><span class="map-pin">✦</span><span class="art-label">EXPLORE THE PROCESS</span></div></section>
    <div class="create-grid">
      <form class="card plan-form" @submit.prevent="submit">
        <div class="section-heading"><div><span class="eyebrow muted">YOUR NEXT JOURNEY</span><h2>想去哪里走走？</h2></div><span class="step-tag">01 / 03</span></div>
        <div class="mode-switch" aria-label="生成模式"><button type="button" :class="{selected:form.mode==='demo'}" @click="form.mode='demo'">演示体验</button><button type="button" :class="{selected:form.mode==='live'}" :disabled="!auth.liveReady" @click="form.mode='live'">真实生成 <span v-if="!auth.liveReady">· 待连接</span></button></div>
        <p class="mode-note">{{form.mode==='demo'?'使用固定样例体验协作与回放，不调用模型或在线工具。':'连接真实模型与在线资料，生成属于你的旅行计划。'}}</p>
        <p v-if="restricted && !error" class="permission-note">{{permissionNote}}
          <button v-if="auth.inviteCodeEnabled" type="button" class="text-button" @click="auth.openAuth('activate')">邀请码激活</button>
        </p>
        <details class="natural-input"><summary><Sparkles :size="15"/> 也可以用一句话描述旅程 <ChevronRight :size="15"/></summary><textarea v-model="parseText" placeholder="例如：2026-12-10 去杭州玩3天，2人，预算3000，喜欢文化和美食" maxlength="2000" aria-label="自然语言需求"></textarea><button class="text-button" type="button" :disabled="parsing || busy || !auth.loaded" @click="parse">{{parsing?'正在整理…':'整理到表单'}} <ArrowRight :size="14"/></button><p v-if="parseInfo" class="help" role="status">{{parseInfo}}</p></details>
        <label class="field"><span><MapPin :size="15"/> 目的地</span><input v-model="form.destination" required maxlength="80" placeholder="一座你想探索的城市"></label>
        <div class="field-row"><label class="field"><span><CalendarDays :size="15"/> 出发日期</span><input v-model="form.start_date" type="date" required></label><label class="field"><span>返回日期</span><input v-model="form.end_date" type="date" :min="form.start_date" required></label></div>
        <div class="field-row"><label class="field"><span><Users :size="15"/> 出行人数</span><div class="input-unit"><input v-model.number="form.group_size" type="number" min="1" max="20" required><span>人</span></div></label><label class="field"><span><Wallet :size="15"/> 总预算 · 全体</span><div class="input-unit"><input v-model.number="form.budget_total" type="number" min="1" max="10000000" required><span>元</span></div></label></div>
        <div class="field"><span>这次，更想体验什么？</span><div class="interest-chips"><button v-for="s in ['文化','美食','自然','摄影','徒步','亲子']" :key="s" type="button" :class="{selected:form.interests?.includes(s)}" @click="toggle(s)"><Check v-if="form.interests?.includes(s)" :size="12"/>{{s}}</button></div></div>
        <details class="more-preferences"><summary>更多旅行偏好 <span>节奏、交通、住宿与饮食</span></summary><div class="field-row"><label class="field"><span>活动节奏</span><select v-model="form.activity_level"><option>轻松</option><option>适中</option><option>紧凑</option></select></label><label class="field"><span>交通偏好</span><input v-model="form.transportation_preference" maxlength="80"></label></div><label class="field"><span>住宿偏好</span><input v-model="form.accommodation_preference" maxlength="80"></label><label class="field"><span>饮食限制</span><input v-model="form.dietary_restrictions" maxlength="300" placeholder="如素食、过敏食物"></label><label class="field"><span>其他需求</span><textarea v-model="form.special_requirements" maxlength="1000" placeholder="如无障碍需求、同行长者"></textarea></label></details>
        <p v-if="error" class="error-banner" role="alert">{{error}}
          <button v-if="restricted && auth.inviteCodeEnabled" type="button" class="text-button" @click="auth.openAuth('activate')">邀请码激活</button>
        </p>
        <button class="primary generate-button" :disabled="busy || parsing || !auth.loaded"><LoaderCircle v-if="busy" :size="18" class="spin"/><Sparkles v-else :size="18"/>{{busy?'正在创建旅程…':form.mode==='demo'?'开启协作演示':'开始规划旅程'}}<ArrowUpRight :size="19"/></button>
      </form>
      <aside class="create-aside"><section class="workflow-preview card"><div class="eyebrow muted">BUILT TO WORK TOGETHER</div><h3>一份行程，<br>多个专业视角。</h3><p>从资料到安排，每一步都看得见。</p><div class="mini-workflow"><div class="mini-node"><ScanLine :size="18"/><span>需求整理</span><small>明确旅行约束</small></div><div class="mini-branch"><div class="mini-node"><CompassIcon/><span>旅行顾问</span></div><div class="mini-node"><CloudSun :size="18"/><span>天气分析</span></div></div><div class="mini-node"><Wallet :size="18"/><span>预算分析</span><small>统一费用口径</small></div><div class="mini-node accent"><Route :size="18"/><span>行程编排</span><small>形成每日安排</small></div><div class="mini-node"><Check :size="18"/><span>规则校验</span><small>检查与必要修订</small></div></div><span class="preview-label">工作流预览 · 实际执行后可逐步回放</span></section><section class="small-feature"><span class="feature-number">↺</span><div><h4>旅行建议，也能追溯来处。</h4><p>在行程中点击关联节点，查看产出与资料；在时间轴上回看协作过程。</p></div></section></aside>
    </div>
    <footer class="page-footer"><span>行迹 · 把旅程写成可见的过程</span><span>EXPLORE. OBSERVE. REPLAY.</span></footer>
  </div>
</template>
<script lang="ts">
import { Compass as CompassIcon } from 'lucide-vue-next'
export default {components:{CompassIcon}}
</script>
