<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import rawReport from '../evaluation/report.json'
type Step = {seq:number;id:string;type:string;node:string;start:number;end:number;data:unknown;state:unknown}
type Run = {strategy:string;seed:number;metrics:{valid_plan:boolean;correct_infeasible:boolean;simulated_seconds:number;tool_calls:number;fault_observed:boolean;recovered:boolean|null;errors:string[];checks:Record<string,boolean>};plan:unknown;events:Step[];engine_wall_ms:number}
type Pair = {id:string;seed:number;case:{name:string;budget:number};runs:Run[];comparison:{speed:string;speed_comparable:boolean}}
const report=rawReport as unknown as {version:string;fixture_sha256:string;limits:unknown;sensitivity:{handoff_seconds:number;single:number;multi:number;tie:number;comparable:number}[];summary:Record<string,{runs:number;valid_plans:number;correct_infeasible:number;fault_runs:number;recovered:number;speed_wins_on_valid_pairs:number}>;pairs:Pair[]}
let saved:{pair?:string;cursor?:number}={}
try{const value=JSON.parse(sessionStorage.getItem('xingji:lab:replay')||'{}');if(value&&typeof value==='object')saved=value}catch{/* Invalid local cursor resets to the start. */}
const query=new URLSearchParams(window.location.search)
if(report.pairs.some(p=>p.id===query.get('pair'))){saved={pair:query.get('pair')!,cursor:0}}
const pairId=ref(report.pairs.some(p=>p.id===saved.pair)?saved.pair!:report.pairs[0]!.id)
const pair=computed(()=>report.pairs.find(p=>p.id===pairId.value)!)
const steps=computed(()=>pair.value.runs.flatMap(run=>run.events.map(event=>({run:run.strategy,event}))).sort((a,b)=>a.event.end-b.event.end||a.event.seq-b.event.seq||a.run.localeCompare(b.run)))
const cursor=ref(Math.max(0,Math.min(steps.value.length,Number.isFinite(saved.cursor)?saved.cursor!:0)))
const current=computed(()=>steps.value[cursor.value-1])
const playing=ref(false)
let timer:ReturnType<typeof setInterval>|undefined
function pause(){playing.value=false;if(timer)clearInterval(timer);timer=undefined}
function play(){if(playing.value)return pause();if(cursor.value===steps.value.length)cursor.value=0;playing.value=true;timer=setInterval(()=>{cursor.value++;if(cursor.value>=steps.value.length)pause()},500)}
function jump(index:number){pause();cursor.value=Math.max(0,Math.min(index,steps.value.length))}
function visible(mode:string){return steps.value.slice(0,cursor.value).filter(s=>s.run===mode)}
function snapshot(mode:string){return visible(mode).at(-1)?.event.state||{evidence:{},plan:null}}
watch(pairId,()=>{pause();cursor.value=0})
watch([pairId,cursor],()=>{try{sessionStorage.setItem('xingji:lab:replay',JSON.stringify({pair:pairId.value,cursor:cursor.value}))}catch{/* Replay works without storage. */}})
onBeforeUnmount(pause)
const labels:Record<string,string>={single:'单 Agent',multi:'多 Agent',request:'需求与故障',handoff:'分派 / 汇合',tool_result:'工具返回',timeout:'工具超时',merge:'接收资料',proposal:'行程提案',validation:'约束校验',repair:'修订',final:'交付',quota:'额度限制'}
const pretty=(value:unknown)=>JSON.stringify(value,null,2)
</script>

<template>
  <section class="page eval-page">
    <p class="eval-tag">LOCAL EXPERIMENT · {{report.version}}</p>
    <h1>先比较，再选择架构。</h1>
    <p>模拟数据 · 确定性策略 · 无模型调用 · 本地回放。允许单 Agent 赢，分别看约束、速度和恢复。</p>
    <div class="eval-notice">时间为模拟工具延迟与协作开销；另列引擎墙钟耗时。此实验比较编排机制，真实模型能力尚未评测。</div>
    <div class="eval-summary">
      <article v-for="(s,mode) in report.summary" :key="mode"><h2>{{labels[mode]}}</h2><p>有效计划 <strong>{{s.valid_plans}} / {{s.runs}}</strong></p><p>正确报告无解 {{s.correct_infeasible}} / {{s.runs}}</p><p>故障恢复 {{s.recovered}} / {{s.fault_runs}} 个观测故障执行</p><p>双方有效时速度获胜 {{s.speed_wins_on_valid_pairs}} 对</p></article>
    </div>
    <label class="eval-select">配对旅行任务与种子<select v-model="pairId" aria-label="选择评测任务"><option v-for="p in report.pairs" :key="p.id" :value="p.id">{{p.case.name}} · seed {{p.seed}}</option></select></label>
    <p>全体预算 ¥{{pair.case.budget}} · 相同工具、规划函数、评分器和额度。速度比较：{{pair.comparison.speed_comparable?(pair.comparison.speed==='tie'?'平局':labels[pair.comparison.speed]+' 更快'):'双方未同时交付有效计划，不判速度胜负'}}。</p>
    <details><summary>实验规则、额度与数据指纹</summary><pre>{{pretty(report.limits)}}</pre><p class="eval-hash">Fixture SHA256：{{report.fixture_sha256}}</p><p>单 Agent 顺序查询；多 Agent 最多两路并行，分派 / 汇合各 2 模拟秒。三个种子是延迟敏感性检查，不是独立用户样本。失败不计有效计划；无故障样本不进入恢复分母。</p></details>
    <details><summary>协作开销敏感性：胜负是否依赖假设？</summary><p v-for="s in report.sensitivity" :key="s.handoff_seconds">分派 / 汇合各 {{s.handoff_seconds}} 秒：单 Agent 更快 {{s.single}} 对，多 Agent 更快 {{s.multi}} 对，平局 {{s.tie}} 对；双方有效 {{s.comparable}} 对。此表另行复算，不混入主实验分母。</p></details>
    <div class="eval-controls"><button class="secondary" @click="jump(0)">回到起点</button><button class="secondary" @click="jump(cursor-1)">上一步</button><button class="secondary" @click="play">{{playing?'暂停':'播放'}}</button><button class="secondary" @click="jump(cursor+1)">下一步</button><output aria-label="回放步数">{{cursor}} / {{steps.length}}</output><input aria-label="评测回放进度" type="range" min="0" :max="steps.length" :value="cursor" @input="jump(Number(($event.target as HTMLInputElement).value))"></div>
    <label class="eval-select">跳转到任意步骤<select aria-label="跳转评测步骤" :value="cursor" @change="jump(Number(($event.target as HTMLSelectElement).value))"><option :value="0">起点</option><option v-for="(step,i) in steps" :key="step.event.id" :value="i+1">{{i+1}} · {{labels[step.run]}} · {{step.event.node}} · {{labels[step.event.type]}} · {{step.event.end}}s</option></select></label>
    <div class="eval-runs">
      <article v-for="run in pair.runs" :key="run.strategy" class="eval-run">
        <h2>{{labels[run.strategy]}}</h2>
        <p>最终评分：{{run.metrics.valid_plan?'有效计划':run.metrics.correct_infeasible?'正确报告无解':'未交付有效计划'}} · {{run.metrics.simulated_seconds}} 模拟秒 · {{run.metrics.tool_calls}} 次工具调用</p>
        <p>引擎墙钟 {{run.engine_wall_ms}} ms · 故障恢复 {{run.metrics.recovered===null?'无故障，不适用':run.metrics.recovered?'成功':'失败'}}</p>
        <details><summary>最终逐项校验</summary><ul><li v-for="(passed,name) in run.metrics.checks" :key="name">{{passed?'✓':'✕'}} {{name}}</li></ul><p>{{run.metrics.errors.join('、')}}</p></details>
        <h3>已回放事件 · {{visible(run.strategy).length}}</h3>
        <div class="eval-events"><button v-for="s in visible(run.strategy)" :key="s.event.id" :class="{selected:current?.event.id===s.event.id,fault:s.event.type==='timeout'}" @click="jump(steps.findIndex(x=>x.event.id===s.event.id)+1)"><span>{{s.event.end}}s · {{s.event.node}}</span><strong>{{labels[s.event.type]||s.event.type}}</strong></button><p v-if="!visible(run.strategy).length">尚未读取执行事件。</p></div>
        <details><summary>此刻的状态快照</summary><pre>{{pretty(snapshot(run.strategy))}}</pre></details>
      </article>
    </div>
    <article class="eval-detail" aria-label="评测步骤详情"><h2>步骤详情</h2><template v-if="current"><p>{{labels[current.run]}} · {{current.event.node}} · {{labels[current.event.type]}} · {{current.event.start}} → {{current.event.end}} 模拟秒</p><pre>{{pretty(current.event.data)}}</pre></template><p v-else>点击下一步，查看工具输入、返回、错误、校验与修订。</p></article>
  </section>
</template>

<style scoped>
.eval-page{padding-bottom:48px;max-width:1450px}.eval-tag{letter-spacing:2px;color:#197f6d;font-size:11px}.eval-page h1{font-size:32px}.eval-page p{line-height:1.9}.eval-notice{background:#e6f1ed;padding:16px;border-radius:10px;line-height:1.8}.eval-summary,.eval-runs{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin:24px 0}.eval-summary article,.eval-run,.eval-detail{background:white;border:1px solid #dbe6e2;border-radius:12px;padding:24px;min-width:0}.eval-summary strong{color:#197f6d}.eval-select{display:block;margin:24px 0}.eval-select select{display:block;width:100%;margin-top:10px;padding:12px;border:1px solid #b8cec5;border-radius:8px;background:white;color:#173d42}.eval-controls{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin:24px 0}.eval-controls input{flex:1;min-width:180px}.eval-controls output{font-variant-numeric:tabular-nums}.eval-events{height:300px;overflow:auto;margin-bottom:20px}.eval-events button{display:flex;justify-content:space-between;gap:10px;width:100%;padding:13px;text-align:left;border-bottom:1px solid #e2eae6;font-size:12px}.eval-events button.selected{background:#dcf0e9}.eval-events button.fault{color:#b34c27}.eval-page pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#eff5f2;padding:14px;font-size:12px;line-height:1.6;max-height:450px;overflow:auto}.eval-hash{overflow-wrap:anywhere}.eval-page summary{cursor:pointer;color:#197f6d}.eval-detail{margin-top:24px}@media(max-width:760px){.eval-summary,.eval-runs{grid-template-columns:1fr}.eval-page h1{font-size:25px}.eval-run,.eval-detail{padding:18px}.eval-controls{position:sticky;top:0;background:#f5f7f6;z-index:2;padding:10px 0}.eval-controls button{padding:8px}.eval-events{height:230px}}
</style>
