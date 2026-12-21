<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount, markRaw } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { VueFlow } from '@vue-flow/core'
import { Background } from '@vue-flow/background'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import { ArrowLeft, ArrowUpRight, Play, Pause, SkipBack, SkipForward, Download, Clock3, Waypoints, Coins, ChevronRight, ExternalLink, X, Radio, RotateCcw, AlertCircle, Check, MapPin } from 'lucide-vue-next'
import AgentNode from '../components/AgentNode.vue'
import { api, ApiError, base, statusText, duration } from '../api/client'
import type { Task, Event, WorkflowNode, TaskMemory, CorrectionRecord, TaskCorrectionRequest } from '../api/client'
import { useAuth } from '../stores/auth'
const route=useRoute(),router=useRouter(),auth=useAuth()
const missing=ref(false)
const task=ref<Task|null>(null),events=ref<Event[]>([]),definitions=ref<WorkflowNode[]>([]),error=ref(''),connection=ref('连接中')
const selected=ref('brief'),drawer=ref(false),tab=ref('workflow'),replay=ref(false),cursor=ref(0),playing=ref(false)
const memory=ref<TaskMemory|null>(null),memoryUnavailable=ref(false),correction=ref(''),actionError=ref('')
const action=ref<'retry'|'resume'|'correct'|null>(null)
let stream:EventSource|undefined,poll:ReturnType<typeof setTimeout>|undefined,timer:ReturnType<typeof setInterval>|undefined
let generation=0,refreshVersion=0
const terminal=computed(()=>!!task.value&&['completed','partial','failed'].includes(task.value.status))
const canResume=computed(()=>Object.values(task.value?.nodes??{}).some(node=>
  typeof node==='object'&&node!==null&&'status' in node&&(node.status==='completed'||node.status==='partial')
))
const dayConstraints=computed(()=>Object.entries(memory.value?.day_constraints??{}))
const correctionHistory=computed<CorrectionRecord[]>(()=>[...(memory.value?.history??[])].reverse())
const visible=computed(()=>replay.value?events.value.slice(0,cursor.value):events.value)
const visibleResult=computed(()=>!replay.value||visible.value.some(e=>e.type==='task_completed')?task.value?.result:null)
type TraceNode={status:string,input?:Record<string,unknown>,output?:Record<string,unknown>,duration?:number,error?:string,attempt?:number}
const states=computed(()=>{
  const state:Record<string,TraceNode>={}
  for(const n of definitions.value)state[n.id]={status:'idle'}
  for(const e of visible.value){
    if(e.type==='memory_updated'&&Array.isArray(e.data.invalidated_nodes)){
      for(const id of [...e.data.invalidated_nodes,'validate']){
        if(state[id])state[id]={status:'idle'}
      }
    }
    const n=e.node_id;if(!n||!state[n])continue
    if(e.type==='node_started')state[n]={status:'running',input:e.data.input as Record<string,unknown>,attempt:e.attempt}
    if(e.type==='node_completed')state[n]={...state[n],status:e.data.status as string,output:e.data.output as Record<string,unknown>,duration:e.data.duration as number}
    if(e.type==='node_failed')state[n]={...state[n],status:'failed',error:e.data.error as string}
    if(e.type==='node_skipped'&&!['completed','partial'].includes(state[n].status))state[n]={...state[n],status:'completed'}
  }
  const lastRunEvent=visible.value.filter(e=>['task_completed','memory_updated','task_resumed_queued'].includes(e.type)).at(-1)
  if(lastRunEvent?.type==='task_completed'&&state.repair?.status==='idle')state.repair.status='skipped'
  return state
})
const selectedDef=computed(()=>definitions.value.find(n=>n.id===selected.value))
const selectedState=computed(()=>states.value[selected.value]||{status:'idle'})
const selectedCalls=computed(()=>visible.value.filter(e=>e.node_id===selected.value&&(
  e.type.startsWith('tool_')||e.type.startsWith('model_')||e.type==='context_selected'
)))
const selectedOutput=computed(()=>selectedState.value.output)
const points:Record<string,{x:number,y:number}>={brief:{x:200,y:0},advisor:{x:45,y:120},weather:{x:355,y:120},budget:{x:200,y:245},itinerary:{x:200,y:365},validate:{x:200,y:485},repair:{x:490,y:485}}
const flowNodes=computed(()=>definitions.value.map(n=>({id:n.id,type:'agent',position:points[n.id]||{x:0,y:0},data:{id:n.id,label:n.label,status:states.value[n.id]?.status||'idle',duration:states.value[n.id]?.duration,selected:selected.value===n.id}})))
const flowEdges=computed(()=>{
  const edges=definitions.value.flatMap(n=>n.dependencies.map(d=>({id:d+'-'+n.id,source:d,target:n.id,animated:states.value[n.id]?.status==='running',style:{stroke:['completed','partial'].includes(states.value[d]?.status||'')&&!['idle','skipped'].includes(states.value[n.id]?.status||'idle')?'#219f8c':'#cdd9d9',strokeWidth:1.5},type:'smoothstep'})))
  if(visible.value.some(e=>e.node_id==='validate'&&e.attempt===2))edges.push({id:'repair-validate',source:'repair',target:'validate',animated:false,style:{stroke:'#219f8c',strokeWidth:1.5},type:'smoothstep'})
  return edges
})
const nodeTypes={agent:markRaw(AgentNode)}
const lastEvent=computed(()=>visible.value.at(-1))
const modelCalls=computed(()=>visible.value.filter(e=>e.type==='model_started').length)
const toolCalls=computed(()=>visible.value.filter(e=>e.type==='tool_started').length)
const tokenUsage=computed(()=>{const starts=visible.value.filter(e=>e.type==='model_started'),done=visible.value.filter(e=>e.type==='model_completed');if(!starts.length||starts.length!==done.length)return '未提供';let count=0;for(const e of done){const usage=e.data.usage as Record<string,number|null>|undefined;if(usage?.input_tokens==null||usage?.output_tokens==null)return '未提供';count+=usage.input_tokens+usage.output_tokens}return count.toLocaleString()})
const elapsed=computed(()=>{if(!task.value||!visible.value.length)return '—';if(!replay.value&&task.value.stats?.duration!=null)return duration(Number(task.value.stats.duration));return duration((new Date(lastEvent.value!.timestamp).getTime()-new Date(task.value.created_at).getTime())/1000)})
const eventLabel:Record<string,string>={
  task_queued:'任务已排队',task_started:'开始协作',node_started:'节点开始',node_completed:'节点完成',node_failed:'节点失败',
  model_started:'调用模型',model_completed:'模型响应',model_error:'模型连接异常',
  tool_started:'调用工具',tool_completed:'工具返回',tool_error:'工具缺项',tool_demo:'读取演示样例',tool_cached:'复用检索结果',
  task_completed:'协作结束',task_failed:'任务失败',tool_selected:'模型选择工具',tool_rejected:'工具参数拦截',
  tool_quota_exceeded:'工具额度上限',context_selected:'裁剪节点上下文',task_recovered:'重启恢复排队',
  task_resumed:'断点续跑',task_resumed_queued:'续跑已入队',node_skipped:'复用检查点',memory_updated:'更新任务记忆',
}
function eventSummary(event:Event){
  const data=event.data
  if(event.type==='context_selected'&&typeof data.saved_ratio==='number'){
    const percent=Math.round(data.saved_ratio*100)
    return `${data.raw_chars} → ${data.selected_chars} 字符（${percent<0?'增':'省'} ${Math.abs(percent)}%）`
  }
  if(event.type==='memory_updated'){
    return [`v${data.version}`,data.message].filter(Boolean).join(' · ')
  }
  return [data.tool||data.model||data.label,data.message||data.error].filter(Boolean).join(' · ')
}
function label(id:string|null){return definitions.value.find(n=>n.id===id)?.label||id||'任务'}
function select(id:string){selected.value=id;drawer.value=true}
function trace(id='itinerary'){tab.value='workflow';select(id)}
function pause(){playing.value=false;if(timer)clearInterval(timer);timer=undefined}
function startReplay(){
  if(action.value)return
  generation++
  cleanup()
  replay.value=true
  cursor.value=0
  tab.value='workflow'
}
function live(){
  pause()
  replay.value=false
  cursor.value=events.value.length
  if(route.query.replay==='true'){
    const query={...route.query}
    delete query.replay
    void router.replace({query})
  }
  if(task.value){
    const g=++generation
    if(!terminal.value)connect(task.value.id,g)
    void syncLive(task.value.id,g)
  }
}
function play(){if(playing.value){pause();return}if(cursor.value>=events.value.length)cursor.value=0;playing.value=true;timer=setInterval(()=>{cursor.value++;if(cursor.value>=events.value.length)pause()},600)}
function jump(index:number){pause();cursor.value=Math.max(0,Math.min(events.value.length,index))}
function disconnect(){
  stream?.close()
  stream=undefined
  if(poll)clearTimeout(poll)
  poll=undefined
}
function cleanup(){disconnect();pause()}
function append(items:Event[]){const ids=new Set(events.value.map(e=>e.seq));events.value.push(...items.filter(e=>!ids.has(e.seq)));events.value.sort((a,b)=>a.seq-b.seq)}
async function readEvents(id:string,g:number,version:number){
  let after=events.value.at(-1)?.seq??0
  const items:Event[]=[]
  while(g===generation&&version===refreshVersion){
    const page=await api<{items:Event[],next_after:number}>(`/tasks/${id}/events?after=${after}&limit=1000`)
    items.push(...page.items)
    if(page.items.length<1000)break
    after=page.next_after
  }
  return items
}
async function refresh(id:string,g:number){
  const version=++refreshVersion
  const [detail,items,memoryResult]=await Promise.all([
    api<Task>(`/tasks/${id}`),
    readEvents(id,g,version),
    replay.value?null:api<TaskMemory>(`/tasks/${id}/memory`)
      .then(value=>({value,unavailable:false}))
      .catch(e=>{
        if(e instanceof ApiError && e.status===401)throw e
        return {value:null,unavailable:!(e instanceof ApiError&&e.status===404)}
      }),
  ])
  if(g!==generation||version!==refreshVersion)return
  task.value=detail
  append(items)
  if(memoryResult){
    memoryUnavailable.value=memoryResult.unavailable
    if(!memoryResult.unavailable)memory.value=memoryResult.value
  }
  const endType=detail.status==='failed'?'task_failed':'task_completed'
  if(!replay.value&&terminal.value&&(!stream||stream.readyState===EventSource.CLOSED||events.value.at(-1)?.type===endType)){
    disconnect()
    connection.value='已同步'
    void auth.refreshTasks()
  }
}
function handleAccessError(e:unknown){
  if(!(e instanceof ApiError))return false
  if(e.status===401){
    auth.expire()
    return true
  }
  if(e.status!==404)return false
  cleanup()
  generation++
  task.value=null
  missing.value=true
  error.value='未找到该旅程档案'
  return true
}
async function syncLive(id:string,g:number){
  try{
    await refresh(id,g)
    if(g===generation&&!replay.value&&!terminal.value&&!stream)connect(id,g)
  }catch(e){
    if(g!==generation)return
    if(handleAccessError(e))return
    if(task.value)connection.value='等待网络恢复'
    else error.value=(e as Error).message
  }
}
function connect(id:string,g:number){
  disconnect()
  const source=new EventSource(`${base}/tasks/${id}/stream?after=${events.value.at(-1)?.seq??0}`)
  stream=source
  source.addEventListener('update',e=>{
    if(g!==generation)return
    append([JSON.parse((e as MessageEvent).data)])
    connection.value='实时连接'
  })
  source.addEventListener('end',()=>{
    if(g!==generation)return
    source.close()
    void syncLive(id,g)
  })
  source.onerror=()=>{if(g===generation)connection.value='正在恢复连接'}
  async function pollLive(){
    await syncLive(id,g)
    if(stream===source)poll=setTimeout(pollLive,4000)
  }
  poll=setTimeout(pollLive,4000)
}
watch([()=>route.params.id,()=>auth.loaded,()=>auth.user?.id],async ([value,loaded,userId])=>{
  cleanup()
  const g=++generation,id=String(value)
  task.value=null;events.value=[];memory.value=null;memoryUnavailable.value=false;correction.value=''
  missing.value=false
  error.value='';actionError.value='';action.value=null;replay.value=route.query.replay==='true';cursor.value=0
  drawer.value=false;selected.value='brief';tab.value='workflow';connection.value='连接中'
  if(!value || !loaded)return
  if(!userId){
    error.value='请先登录后查看你的旅程档案'
    return
  }
  try{
    const workflow=await api<{nodes:WorkflowNode[]}>('/workflow')
    if(g!==generation)return
    definitions.value=workflow.nodes
    await syncLive(id,g)
  }catch(e){if(g===generation && !handleAccessError(e))error.value=(e as Error).message}
},{immediate:true})
onBeforeUnmount(()=>{generation++;cleanup()})
async function requestRun(kind:'retry'|'resume'|'correct'){
  if(!task.value||action.value||replay.value)return
  const payload:TaskCorrectionRequest={message:correction.value.trim()}
  if(kind==='correct'&&(!terminal.value||!payload.message||payload.message.length>2000))return
  if(kind!=='correct'&&task.value.status!=='failed')return
  const id=task.value.id,g=generation
  action.value=kind
  actionError.value=''
  try{
    const next=await api<Task>(`/tasks/${id}/${kind}`,{
      method:'POST',
      headers:kind==='retry'?{'Idempotency-Key':crypto.randomUUID()}:undefined,
      body:kind==='correct'?JSON.stringify(payload):undefined,
    })
    if(g!==generation)return
    if(kind==='retry'){
      void auth.refreshTasks()
      await router.push(`/tasks/${next.id}`)
      return
    }
    pause()
    if(kind==='correct')correction.value=''
    replay.value=false
    task.value=next
    tab.value='workflow'
    connection.value='连接中'
    action.value=null
    const nextGeneration=++generation
    connect(id,nextGeneration)
    void syncLive(id,nextGeneration)
  }catch(e){
    if(g===generation && !handleAccessError(e))actionError.value=(e as Error).message
  }finally{
    if(g===generation)action.value=null
  }
}
function json(value:unknown){return JSON.stringify(value,null,2)}
function safeUrl(url:string){return /^https?:\/\//i.test(url)?url:'#'}
</script>
<template>
<div class="page task-page">
  <p v-if="error" class="error-banner" role="alert">{{error}}
    <button v-if="!auth.user" class="text-button" @click="auth.openAuth('login',error)">立即登录</button>
    <RouterLink v-else-if="missing" class="text-button" to="/">返回工作台</RouterLink>
  </p>
  <div v-if="!task&&!error" class="loading-page">正在读取旅程…</div>
  <template v-if="task">
    <div class="task-heading"><div><RouterLink class="back-link" to="/"><ArrowLeft :size="14"/> 返回工作空间</RouterLink><div class="eyebrow muted">JOURNEY IN THE MAKING</div><h1>{{task.request.destination}}<span>，让旅程有迹可循。</span></h1><p><CalendarDaysIcon :size="14"/>{{task.request.start_date}} — {{task.request.end_date}}<span>·</span>{{task.request.group_size}} 人同行<span>·</span>¥{{task.request.budget_total.toLocaleString()}} 总预算</p></div><div class="task-actions"><span class="mode-tag" :class="task.request.mode">{{task.request.mode==='demo'?'演示样例':'真实生成'}}</span><span class="status-badge" :class="task.status"><span></span>{{statusText[task.status]}}</span></div></div>
    <div class="demo-notice" v-if="task.request.mode==='demo'"><AlertCircle :size="15"/>演示使用固定样例，无模型和在线工具调用；安排与费用均为示意。你可以完整体验节点查看、结果关联和过程回放。</div>
    <div class="metrics"><div><Clock3 :size="17"/><span>任务总耗时<strong>{{elapsed}}</strong></span></div><div><Waypoints :size="17"/><span>模型 / 工具调用<strong>{{modelCalls}} <small>/</small> {{toolCalls}}</strong></span></div><div><Coins :size="17"/><span>Token 用量<strong>{{tokenUsage}}</strong></span></div><div><Radio :size="17"/><span>{{replay?'历史回放':'事件流'}}<strong class="metric-small">{{replay?`${cursor} / ${events.length} 条事件`:connection}}</strong></span></div></div>
    <div class="workspace-toolbar"><div class="tabs"><button :class="{active:tab==='workflow'}" @click="tab='workflow'">协作现场 <span>{{definitions.length}}</span></button><button :class="{active:tab==='result'}" @click="tab='result'">旅行计划 <span v-if="task.result">✓</span></button><button :class="{active:tab==='sources'}" @click="tab='sources'">资料来源 <span>{{task.sources.length}}</span></button></div><button v-if="events.length&&!replay" class="secondary small" :disabled="!!action" @click="startReplay"><RotateCcw :size="14"/> 回放过程</button><button v-if="replay" class="text-button" @click="live">返回完整记录 <ArrowUpRight :size="14"/></button></div>
    <section v-if="replay" class="replay-bar"><span class="replay-pill">回放</span><button class="icon-button" aria-label="回到起点" @click="jump(0)"><SkipBack :size="17"/></button><button class="play-button" :aria-label="playing?'暂停回放':'播放回放'" @click="play"><Pause v-if="playing" :size="16"/><Play v-else :size="16"/></button><button class="icon-button" aria-label="上一步" @click="jump(cursor-1)">−</button><input aria-label="回放进度" type="range" min="0" :max="events.length" :value="cursor" @input="jump(Number(($event.target as HTMLInputElement).value))"><button class="icon-button" aria-label="下一步" @click="jump(cursor+1)"><SkipForward :size="17"/></button><small>{{cursor}} / {{events.length}}</small></section>
    <div v-if="task.status==='failed'&&!replay" class="error-banner task-failure">
      <span>{{task.error||'任务执行失败'}}</span>
      <div class="failure-actions">
        <button v-if="canResume" class="primary small" :disabled="!!action" @click="requestRun('resume')">{{action==='resume'?'正在续跑…':'从断点续跑'}}</button>
        <button class="secondary small" :disabled="!!action" @click="requestRun('retry')">重试任务（新建） <RotateCcw :size="14"/></button>
      </div>
    </div>
    <p v-if="!replay&&actionError" class="error-banner" role="alert">{{actionError}}</p>
    <section v-if="terminal&&!replay" class="card task-memory" aria-labelledby="memory-heading">
      <div class="memory-heading">
        <h3 id="memory-heading">任务记忆与更正</h3>
        <span v-if="memory" class="memory-version">v{{memory.version}}</span>
      </div>
      <p v-if="memoryUnavailable" class="help">任务记忆暂未同步，请稍后刷新查看。</p>
      <dl v-else class="memory-facts">
        <div>
          <dt>每日约束</dt>
          <dd v-if="!dayConstraints.length">暂无记录</dd>
          <dd v-for="[date,constraints] in dayConstraints" :key="date">{{date}} · {{constraints.join('、')}}</dd>
        </div>
        <div>
          <dt>规避偏好</dt>
          <dd>{{memory?.avoid_preferences?.join('、')||'暂无记录'}}</dd>
        </div>
      </dl>
      <details v-if="correctionHistory.length" class="correction-history">
        <summary>更正历史（{{correctionHistory.length}}）</summary>
        <ol>
          <li v-for="record in correctionHistory" :key="record.version">
            <p><strong>v{{record.version}}</strong> {{record.message||'更新任务约束'}}</p>
            <p>失效重算 · {{record.invalidated_nodes.map(label).join('、')||'无'}}</p>
            <p>复用检查点 · {{record.preserved_nodes.map(label).join('、')||'无'}}</p>
          </li>
        </ol>
      </details>
      <form class="correction-form" @submit.prevent="requestRun('correct')">
        <label for="correction-message">更正要求</label>
        <textarea id="correction-message" v-model="correction" rows="2" maxlength="2000" :disabled="!!action" placeholder="例如：改成三个人、第二天别安排户外、预算提高到4000"></textarea>
        <button class="primary small" type="submit" :disabled="!!action||!correction.trim()">{{action==='correct'?'正在提交…':'提交更正并重算'}}</button>
      </form>
    </section>
    <section v-show="tab==='workflow'" class="workbench">
      <div class="graph-panel card"><div class="graph-heading"><div><span class="eyebrow muted">THE COLLABORATION</span><h3>{{replay?'回看协作的每一步':'专业视角，汇成一条路线。'}}</h3></div><span class="graph-hint">点击节点查看详情 <ArrowUpRight :size="15"/></span></div><div class="graph-canvas"><VueFlow :nodes="flowNodes" :edges="flowEdges" :node-types="nodeTypes" :nodes-draggable="false" :nodes-connectable="false" :zoom-on-scroll="false" :pan-on-drag="true" :min-zoom=".45" :max-zoom="1.4" :fit-view-on-init="true" :fit-view-params="{padding:.16}" @node-click="({node})=>select(node.id)"><Background :gap="22" :size="1" pattern-color="#d4dfde"/></VueFlow></div><div class="mobile-stages"><button v-for="n in definitions" :key="n.id" @click="select(n.id)"><span class="history-dot" :class="states[n.id]?.status"></span><strong>{{n.label}}</strong><small>{{statusText[states[n.id]?.status||'idle']}}</small><ChevronRight :size="15"/></button></div><div class="graph-legend"><span><i class="legend-dot completed"></i>已完成</span><span><i class="legend-dot running"></i>执行中</span><span><i class="legend-dot partial"></i>有缺项</span><span><i class="legend-dot idle"></i>待执行</span></div></div>
      <div v-if="drawer" class="drawer-backdrop" @click="drawer=false"></div>
      <aside class="node-panel card" :class="{'drawer-open':drawer}"><div class="node-panel-top"><span class="eyebrow muted">AGENT INSPECTOR</span><button class="mobile-only icon-button" aria-label="关闭节点详情" @click="drawer=false"><X :size="18"/></button></div><h2>{{selectedDef?.label}}</h2><p class="node-description">{{selectedDef?.description}}</p><span class="status-badge" :class="selectedState.status"><span></span>{{statusText[selectedState.status]}}</span><div class="node-meta"><span>执行次数<strong>{{selectedState.attempt||'—'}}</strong></span><span>节点耗时<strong>{{duration(selectedState.duration)}}</strong></span></div>
        <div v-if="selectedState.input" class="inspector-section"><h4>输入摘要</h4><p>{{selectedState.input.destination}} · {{selectedState.input.date_range}}</p><p>{{selectedState.input.group_size}} 人 · 总预算 ¥{{selectedState.input.budget_total}}</p></div>
        <div v-if="selectedOutput" class="inspector-section"><h4>公开产出</h4><p>{{selectedOutput.summary||'结构化产出已保存，可展开查看。'}}</p><ul v-if="Array.isArray(selectedOutput.suggestions)"><li v-for="(s,i) in selectedOutput.suggestions" :key="i">{{s}}</li></ul><div v-if="Array.isArray(selectedOutput.warnings)&&selectedOutput.warnings.length" class="warning-note"><p v-for="(w,i) in selectedOutput.warnings" :key="i">{{w}}</p></div><details class="raw-output"><summary>查看结构化产出</summary><pre>{{json(selectedOutput)}}</pre></details></div>
        <p v-if="selectedState.error" class="error-banner">{{selectedState.error}}</p><p v-if="selectedState.status==='idle'" class="inspector-empty">这个节点尚未执行。<br>执行后，你会在这里看到输入、调用与产出。</p><p v-if="selectedState.status==='skipped'" class="inspector-empty">规则校验已通过，本次未触发行程修订。</p>
        <div v-if="selectedCalls.length" class="inspector-section"><h4>调用记录</h4><div v-for="e in selectedCalls" :key="e.seq" class="call-item"><span>{{eventLabel[e.type]||e.type}}</span><small v-if="eventSummary(e)">{{eventSummary(e)}}</small><p v-if="e.data.query">{{e.data.query}}</p><details v-if="e.data.sources"><summary>查看返回来源</summary><pre>{{json(e.data.sources)}}</pre></details></div></div>
      </aside>
    </section>
    <section v-if="tab==='workflow'" class="timeline card"><div class="section-heading"><div><span class="eyebrow muted">EVENT JOURNAL</span><h3>协作手记</h3></div><small>{{visible.length}} 条已记录事件</small></div><div class="event-scroll"><button v-for="(e,i) in visible.slice().reverse()" :key="e.seq" class="event-row" :class="{'event-with-summary':e.type==='context_selected'||e.type==='memory_updated'}" @click="e.node_id&&select(e.node_id)"><span class="event-number">{{(visible.length-i).toString().padStart(2,'0')}}</span><span class="event-node">{{label(e.node_id)}}</span><span>{{eventLabel[e.type]||e.type}}</span><small>{{eventSummary(e)}}</small><time>{{new Date(e.timestamp).toLocaleTimeString('zh-CN',{hour12:false})}}</time></button><p v-if="!visible.length" class="inspector-empty">尚无执行事件。向前播放，看看旅程如何开始。</p></div></section>
    <section v-if="tab==='result'" class="result-area"><template v-if="visibleResult"><div class="result-header card"><div><span class="eyebrow muted">YOUR ITINERARY</span><h2>把期待，落在每一天。</h2><p>{{visibleResult.summary}}</p></div><div class="export-actions"><a class="secondary small" :href="`${base}/tasks/${task.id}/export?format=markdown`"><Download :size="14"/> Markdown</a><a class="secondary small" :href="`${base}/tasks/${task.id}/export?format=json`">JSON</a></div></div><div class="result-grid"><div class="day-plans"><article v-for="(day,index) in visibleResult.days" :key="day.date" class="day-card card"><div class="day-header"><span class="day-number">{{(index+1).toString().padStart(2,'0')}}</span><div><small>{{day.date}}</small><h3>{{day.title}}</h3></div><button class="text-button" @click="trace(day.node_id)">查看编排依据 <ArrowUpRight :size="14"/></button></div><div v-for="(a,i) in day.activities" :key="i" class="activity"><time>{{a.start}}<span>{{a.end}}</span></time><div class="activity-content"><h4>{{a.title}}</h4><p>{{a.description}}</p><div class="activity-links"><span>¥{{a.cost.toLocaleString()}} · 全体估算</span><a v-for="s in task.sources.filter(s=>a.source_ids?.includes(s.id))" :key="s.id" :href="safeUrl(s.url)" target="_blank" rel="noopener noreferrer">{{s.title}} <ExternalLink :size="11"/></a></div></div></div><div class="day-total">当日合计 <strong>¥{{day.estimated_cost.toLocaleString()}}</strong></div></article></div><aside><section class="card budget-card"><span class="eyebrow muted">BUDGET OVERVIEW</span><h3>留一点旅行的余裕。</h3><div class="budget-total"><small>全程总估算 · CNY</small><strong>¥{{visibleResult.total_cost.toLocaleString()}}</strong></div><div class="budget-meter"><span :style="{width:Math.min(100,visibleResult.total_cost/task.request.budget_total*100)+'%'}"></span></div><p>总预算 ¥{{task.request.budget_total.toLocaleString()}} · {{task.request.group_size}} 人</p><p class="help">{{visibleResult.budget_note}}</p><button class="text-button" @click="trace('budget')">查看预算分析 <ArrowUpRight :size="14"/></button></section><section class="card tips-card"><h3>出发之前</h3><ul><li v-for="tip in visibleResult.local_tips" :key="tip">{{tip}}</li></ul><button class="text-button" @click="trace('weather')">查看天气依据 <ArrowUpRight :size="14"/></button><div v-if="visibleResult.warnings?.length" class="warning-note"><p v-for="w in visibleResult.warnings" :key="w">{{w}}</p></div></section></aside></div></template><div v-else class="empty-result card"><RouteIcon :size="34"/><h3>{{replay?'回放尚未到达行程完成阶段':'行程正在形成'}}</h3><p>你可以在协作现场查看已经完成的节点与阶段产出。</p><button class="secondary" @click="tab='workflow'">查看协作现场 <ArrowRightIcon :size="15"/></button></div></section>
    <section v-if="tab==='sources'" class="sources-panel card"><span class="eyebrow muted">EVIDENCE & SOURCES</span><h2>每条资料，保留来处。</h2><p class="help">来源表示工具实际取得的资料，建议仍需结合获取时间与旅行日期核对。</p><div v-for="s in task.sources" :key="s.id" class="source-item"><div><small>{{s.kind==='weather'?'天气数据':'在线资料'}} · {{s.id}}</small><h3><a :href="safeUrl(s.url)" target="_blank" rel="noopener noreferrer">{{s.title}} <ExternalLink :size="14"/></a></h3><p>{{s.snippet}}</p><small>获取于 {{new Date(s.fetched_at).toLocaleString('zh-CN')}}</small></div><button class="text-button" @click="trace(s.kind==='weather'?'weather':'advisor')">关联节点 <ArrowUpRight :size="14"/></button></div><div v-if="!task.sources.length" class="inspector-empty">{{task.request.mode==='demo'?'演示样例没有在线检索来源。':'本次尚未取得在线资料，相关缺项记录在任务与节点中。'}}</div></section>
  </template>
  <footer class="page-footer"><span>行迹 · 把旅程写成可见的过程</span><span>EXPLORE. OBSERVE. REPLAY.</span></footer>
</div>
</template>
<script lang="ts">
import { CalendarDays as CalendarDaysIcon, Route as RouteIcon, ArrowRight as ArrowRightIcon } from 'lucide-vue-next'
export default {components:{CalendarDaysIcon,RouteIcon,ArrowRightIcon}}
</script>
