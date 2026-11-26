<script setup lang="ts">
import { Handle, Position } from '@vue-flow/core'
import type { NodeProps } from '@vue-flow/core'
import { ScanLine, Compass, CloudSun, Wallet, Route, ShieldCheck, Wrench, Check, LoaderCircle, AlertCircle } from 'lucide-vue-next'
import { statusText, duration } from '../api/client'
defineProps<NodeProps<{label:string,status:string,duration?:number,selected?:boolean,id:string}>>()
const icons:Record<string,any>={brief:ScanLine,advisor:Compass,weather:CloudSun,budget:Wallet,itinerary:Route,validate:ShieldCheck,repair:Wrench}
</script>
<template><div class="agent-node" :class="[data.status,{chosen:data.selected}]">
<Handle type="target" :position="Position.Top"/><div class="agent-node-icon"><component :is="icons[data.id]" :size="19"/></div><div class="agent-node-copy"><strong>{{data.label}}</strong><small>{{statusText[data.status]}}<span v-if="data.duration!=null"> · {{duration(data.duration)}}</span></small></div><LoaderCircle v-if="data.status==='running'" class="spin node-state" :size="15"/><Check v-else-if="data.status==='completed'" class="node-state" :size="15"/><AlertCircle v-else-if="['partial','failed'].includes(data.status)" class="node-state" :size="15"/><Handle type="source" :position="Position.Bottom"/>
</div></template>
