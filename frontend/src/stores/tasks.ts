import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api } from '../api/client'
import type { TaskSummary } from '../api/client'
export const useTasks = defineStore('tasks',()=>{
  const items=ref<TaskSummary[]>([]),total=ref(0)
  async function refresh(){const p=await api<{items:TaskSummary[],total:number}>('/tasks?summary=true&limit=100');items.value=p.items;total.value=p.total}
  return {items,total,refresh}
})
