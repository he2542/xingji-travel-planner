import { defineStore } from 'pinia'
import { ref } from 'vue'
import { api } from '../api/client'
import type { Task } from '../api/client'
export const useTasks = defineStore('tasks',()=>{
  const items=ref<Task[]>([]),total=ref(0)
  async function refresh(){const p=await api<{items:Task[],total:number}>('/tasks?limit=100');items.value=p.items;total.value=p.total}
  return {items,total,refresh}
})
