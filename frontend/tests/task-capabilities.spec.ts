import { expect, test } from '@playwright/test'
import { member, readiness } from './session'
import type { CorrectionRecord, Event, Task } from '../src/api/client'

const id='00000000-0000-4000-8000-000000000001'
const timestamp='2026-12-05T08:00:00Z'
const message='第二天别安排户外'
const context='2000 → 500 字符（省 75%）'

test('resume and successive corrections reconnect the same task, while replay stays local',async({page})=>{
  await page.setViewportSize({width:390,height:844})
  const errors:string[]=[]
  page.on('pageerror',error=>errors.push(error.message))
  const task:Task={
    id,status:'failed',created_at:timestamp,updated_at:timestamp,error:'预算节点执行失败',
    request:{destination:'杭州',start_date:'2026-12-12',end_date:'2026-12-13',
      group_size:2,budget_total:3000,currency:'CNY',dietary_restrictions:'',activity_level:'适中',
      transportation_preference:'公共交通',accommodation_preference:'舒适酒店',special_requirements:'',mode:'demo'},
    nodes:{brief:{status:'partial'},budget:{status:'failed'}},sources:[],stats:{},
  }
  const events:Event[]=[],history:CorrectionRecord[]=[]
  const streams:number[]=[],writes:{path:string,body:unknown}[]=[]
  const apiRequests:string[]=[]
  let nextRun:(()=>void)|undefined
  const add=(type:string,data:Event['data'],node_id:string|null=null)=>
    events.push({seq:events.length+1,task_id:id,node_id,attempt:1,type,timestamp,data})
  add('node_completed',{status:'partial'},'brief')
  add('node_failed',{error:task.error},'budget')
  add('task_failed',{status:'failed'})

  await page.route('**/api/v1/**',async route=>{
    const request=route.request(),url=new URL(request.url())
    const path=url.pathname.split('/api/v1')[1]
    apiRequests.push(path)
    if(path==='/auth/me')return route.fulfill({json:{authenticated:true,user:member}})
    if(path==='/readiness')return route.fulfill({json:readiness})
    if(path==='/tasks')return route.fulfill({json:{items:[],total:0}})
    if(path==='/workflow')return route.fulfill({json:{nodes:[
      {id:'brief',label:'需求整理',description:'需求',dependencies:[]},
      {id:'weather',label:'天气分析',description:'天气',dependencies:['brief']},
      {id:'budget',label:'预算分析',description:'预算',dependencies:['brief']},
    ]}})
    if(path===`/tasks/${id}`)return route.fulfill({json:task})
    if(path.endsWith('/memory')){
      if(!history.length)return route.fulfill({status:404,json:{detail:'没有记忆记录'}})
      return route.fulfill({json:{version:history.length,history,day_constraints:{'2026-12-13':['避免户外']},avoid_preferences:['人群密集场所']}})
    }
    const after=Number(url.searchParams.get('after'))
    if(path.endsWith('/events'))return route.fulfill({json:{items:events.filter(e=>e.seq>after),next_after:events.at(-1)?.seq??after}})
    if(path.endsWith('/stream')){
      streams.push(after)
      nextRun?.()
      nextRun=undefined
      const body=events.filter(e=>e.seq>after)
        .map(e=>`id: ${e.seq}\nevent: update\ndata: ${JSON.stringify(e)}\n\n`).join('')
      return route.fulfill({contentType:'text/event-stream',body:body+'event: end\ndata: {}\n\n'})
    }
    if(path.endsWith('/resume')||path.endsWith('/correct')){
      const body=request.postDataJSON()
      writes.push({path,body})
      if(writes.length===1)return route.fulfill({status:409,json:{detail:'任务没有检查点'}})
      task.status='queued'
      task.error=null
      if(path.endsWith('/resume')){
        add('task_resumed_queued',{status:'queued'})
      }else{
        const record:CorrectionRecord={version:history.length+1,message:body.message,changes:{},
          invalidated_nodes:['budget'],preserved_nodes:['brief','weather'],created_at:timestamp}
        history.push(record)
        add('memory_updated',record)
      }
      nextRun=()=>{
        if(path.endsWith('/resume'))add('task_resumed',{completed_nodes:['brief']})
        add('node_skipped',{},'brief')
        add('node_skipped',{},'weather')
        add('node_started',{},'budget')
        add('context_selected',{raw_chars:2000,selected_chars:500,saved_ratio:.75},'budget')
        add('tool_selected',{tool:'calculate_budget'},'budget')
        add('tool_rejected',{tool:'calculate_budget',message:'Invalid arguments'},'budget')
        add('tool_quota_exceeded',{tool:'calculate_budget',message:'Node tool call limit reached'},'budget')
        add('node_completed',{status:'completed'},'budget')
        task.status='completed'
        add('task_completed',{status:'completed'})
      }
      return route.fulfill({status:202,json:task})
    }
    return route.abort()
  })

  await page.goto('tasks/'+id)
  const memory=page.getByRole('region',{name:'任务记忆与更正'})
  const resume=page.getByRole('button',{name:'从断点续跑'})
  await expect(memory).toBeVisible()
  await expect(page.getByRole('button',{name:'重试任务（新建）'})).toBeVisible()
  await resume.click()
  await expect(page.getByRole('alert')).toHaveText('任务没有检查点')
  await resume.click()
  await expect(page.getByText('续跑已入队',{exact:true})).toBeVisible()
  await expect(page.getByText('断点续跑',{exact:true})).toBeVisible()
  await expect(page.locator('.task-actions .status-badge')).toHaveText('已完成')
  await page.setViewportSize({width:1440,height:1000})
  const correction=page.getByLabel('更正要求')
  for(const [index,text] of [message,'预算提高到4000'].entries()){
    await correction.fill(text)
    await page.getByRole('button',{name:'提交更正并重算'}).click()
    await expect(memory.getByText(`v${index+1}`,{exact:true}).first()).toBeVisible()
    await expect(correction).toHaveValue('')
  }
  expect(new URL(page.url()).pathname).toBe(`/travel/tasks/${id}`)
  expect(streams).toHaveLength(3)
  expect(streams[0]).toBe(3)
  expect(writes.slice(2)).toEqual([message,'预算提高到4000'].map(message=>({path:`/tasks/${id}/correct`,body:{message}})))
  await expect(memory.getByText('2026-12-13 · 避免户外')).toBeVisible()
  await expect(memory.getByText('人群密集场所',{exact:true})).toBeVisible()
  await memory.getByText('更正历史（2）').click()
  await expect(memory.getByText('失效重算 · 预算分析').first()).toBeVisible()
  await expect(memory.getByText('复用检查点 · 需求整理、天气分析').first()).toBeVisible()
  await expect(page.locator('.event-row').getByText(context,{exact:true}).first()).toBeVisible()
  await page.setViewportSize({width:390,height:844})
  await expect(page.locator('.event-row').getByText('v2 · 预算提高到4000',{exact:true})).toBeVisible()
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await page.getByRole('button',{name:'回放过程'}).click()
  const beforeReplay=apiRequests.length
  const progress=page.getByLabel('回放进度')
  await progress.fill(String(events.filter(e=>e.type==='memory_updated').at(-1)!.seq))
  await expect(page.locator('.mobile-stages button').filter({hasText:'预算分析'})).toContainText('待执行')
  await progress.press('End')
  await expect(memory).toHaveCount(0)
  await expect(page.locator('.mobile-stages button').filter({hasText:'需求整理'})).toContainText('部分完成')
  await expect(page.locator('.mobile-stages button').filter({hasText:'天气分析'})).toContainText('已完成')
  await page.locator('.mobile-stages button').filter({hasText:'预算分析'}).click()
  for(const text of ['模型选择工具','工具参数拦截','工具额度上限',context]){
    await expect(page.locator('.node-panel .call-item').getByText(text,{exact:true}).first()).toBeVisible()
  }
  expect(apiRequests).toHaveLength(beforeReplay)

  await page.goto('tasks/'+id+'?replay=true')
  await expect(progress).toHaveValue('0')
  await expect(memory).toHaveCount(0)
  await expect(page.locator('.event-row')).toHaveCount(0)
  const beforeSeek=apiRequests.length
  await progress.press('End')
  await expect(page.locator('.event-row').getByText('v2 · 预算提高到4000',{exact:true})).toBeVisible()
  expect(apiRequests).toHaveLength(beforeSeek)
  expect(errors).toEqual([])
})
