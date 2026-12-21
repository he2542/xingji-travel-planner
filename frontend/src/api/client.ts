import type { components } from './schema'
export type UserView = components['schemas']['UserView']
export type AuthSessionView = components['schemas']['AuthSessionView']
export type AdminUserView = components['schemas']['AdminUserView']
export type AdminUserPage = components['schemas']['AdminUserPage']
export type RegisterRequest = components['schemas']['RegisterRequest']
export type LoginRequest = components['schemas']['LoginRequest']
export type SendCodeRequest = components['schemas']['SendCodeRequest']
export type SendCodeResponse = components['schemas']['SendCodeResponse']
export type CodeLoginRequest = components['schemas']['CodeLoginRequest']
export type ActivateLiveRequest = components['schemas']['ActivateLiveRequest']
export type AdminUserUpdateRequest = components['schemas']['AdminUserUpdateRequest']
export type TravelRequest = components['schemas']['TravelRequest']
export type Task = components['schemas']['TaskView']
export type TaskSummary = components['schemas']['TaskSummary']
export type TaskMemory = components['schemas']['TaskMemory']
export type CorrectionRecord = components['schemas']['CorrectionRecord']
export type TaskCorrectionRequest = components['schemas']['TaskCorrectionRequest']
export type Event = components['schemas']['Event']
export type WorkflowNode = components['schemas']['NodeDefinition']
export const base = import.meta.env.BASE_URL + 'api/v1'
export class ApiError extends Error {
  constructor(message:string, readonly status:number, readonly retryAfter?:number) { super(message) }
}
export async function api<T>(path:string, init?:RequestInit):Promise<T>{
  const response = await fetch(base + path, {...init,credentials:'same-origin',headers:{'Content-Type':'application/json', ...init?.headers}})
  if (!response.ok) {
    const data = await response.json().catch(()=>({detail:response.status===429?'请求过于频繁，请稍后再试':'网络请求失败'}))
    const header=response.status===429?response.headers.get('Retry-After'):null
    const retryAfter=header && /^\d+$/.test(header) && Number.isSafeInteger(Number(header))?Number(header):undefined
    throw new ApiError(typeof data.detail==='string'?data.detail:'请检查日期、人数和预算是否填写正确',response.status,retryAfter)
  }
  return response.json()
}
export const statusText:Record<string,string> = {queued:'排队中',running:'协作中',completed:'已完成',partial:'部分完成',failed:'执行失败',interrupted:'已中断',resumed:'恢复中',pending:'待执行',idle:'待执行',skipped:'未触发'}
export const duration = (seconds?:number) => seconds==null?'—':seconds<1?'< 1 秒':seconds<60?`${seconds.toFixed(1)} 秒`:`${(seconds/60).toFixed(1)} 分钟`
