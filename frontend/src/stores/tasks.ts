import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api, ApiError, type TaskSummary } from '../api/client'

export const useTasks = defineStore('tasks',()=>{
  const items=ref<TaskSummary[]>([]), total=ref(0), historyError=ref('')
  let version=0
  function clear(){
    version++
    items.value=[]
    total.value=0
    historyError.value=''
  }
  async function refresh(){
    const current=++version
    try{
      const page=await api<{items:TaskSummary[],total:number}>('/tasks?summary=true&limit=100')
      if(current!==version)return
      items.value=page.items
      total.value=page.total
      historyError.value=''
      return true
    }catch(e){
      if(current!==version)return
      if(e instanceof ApiError && e.status===401){
        clear()
        return false
      }
      historyError.value=e instanceof ApiError && e.status===429?e.message:'历史暂未连接'
    }
  }
  return {items,total,historyError,refresh,clear}
})
