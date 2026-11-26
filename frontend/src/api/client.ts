import type { components } from './schema'
export type TravelRequest = components['schemas']['TravelRequest']
export type Task = components['schemas']['TaskView']
export type TaskSummary = components['schemas']['TaskSummary']
export type Event = components['schemas']['Event']
export type WorkflowNode = components['schemas']['NodeDefinition']
export const base = import.meta.env.BASE_URL + 'api/v1'
export async function api<T>(path:string, init?:RequestInit):Promise<T>{
  const response = await fetch(base + path, {...init,headers:{'Content-Type':'application/json', ...init?.headers}})
  if (!response.ok) {
    const data = await response.json().catch(()=>({detail:'网络请求失败'}))
    throw new Error(typeof data.detail==='string'?data.detail:'请检查日期、人数和预算是否填写正确')
  }
  return response.json()
}
export const statusText:Record<string,string> = {queued:'排队中',running:'协作中',completed:'已完成',partial:'部分完成',failed:'执行失败',idle:'待执行',skipped:'未触发'}
export const duration = (seconds?:number) => seconds==null?'—':seconds<1?'< 1 秒':seconds<60?`${seconds.toFixed(1)} 秒`:`${(seconds/60).toFixed(1)} 分钟`
