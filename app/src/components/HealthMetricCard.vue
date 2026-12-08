<script setup lang="ts">
import { computed } from 'vue'
import { Activity, ChevronRight, Droplets, FlaskConical, Scale } from 'lucide-vue-next'
import { formatDelta, metricName, observationTime, type Catalog, type Observation, type Trends } from '../health-overview'
const props = defineProps<{ code: string; catalog: Catalog; records: Observation[]; trends: Trends }>()
defineEmits<{ open: [code: string] }>()
const appearances = {
  bp: { icon: Activity, color: '#b84968', tint: '#fff1f5' },
  fbg: { icon: Droplets, color: '#087a67', tint: '#e9f8f3' },
  ldl: { icon: FlaskConical, color: '#5c4cc8', tint: '#f1eeff' },
  weight: { icon: Scale, color: '#945021', tint: '#fff3e8' },
}
const style = computed(() => appearances[props.code as keyof typeof appearances] || appearances.ldl)
const pressure = computed(() => props.code === 'bp' ? props.trends.blood_pressure.slice().sort((a, b) =>
  observationTime(b.pairs.at(-1)!.upper.measured_at) - observationTime(a.pairs.at(-1)!.upper.measured_at))[0] : undefined)
const series = computed(() => (props.trends.metrics[props.code] || []).filter(group => group.points.length).sort((a, b) =>
  observationTime(b.points.at(-1)!.measured_at) - observationTime(a.points.at(-1)!.measured_at))[0])
const pair = computed(() => pressure.value?.pairs.at(-1))
const latest = computed(() => pair.value?.upper || series.value?.points.at(-1))
const unit = computed(() => latest.value?.unit)
const delta = computed(() => {
  if (props.code === 'bp') {
    const change = pressure.value?.latest_change
    return change ? formatDelta(change.upper) + ' / ' + formatDelta(change.lower) : ''
  }
  const change = series.value?.latest_change
  return change ? formatDelta(change.delta) : ''
})
const bars = computed(() => {
  if (!delta.value) return []
  const values = props.code === 'bp'
    ? pressure.value!.pairs.slice(-8).map(({ upper, lower }) => [upper.value, lower.value])
    : series.value!.points.slice(-8).map(row => [row.value])
  const flat = values.flat()
  const low = Math.min(...flat), high = Math.max(...flat)
  const groupWidth = 136 / values.length
  return values.flatMap((group, index) => group.map((value, subIndex) => {
    const width = group.length > 1 ? Math.min(5, groupWidth * .28) : Math.min(9, groupWidth * .48)
    const height = high === low ? 20 : 7 + (value - low) / (high - low) * 22
    const gap = group.length > 1 ? 1 : 0
    const groupBarsWidth = group.length * width + (group.length - 1) * gap
    return { x: 2 + index * groupWidth + (groupWidth - groupBarsWidth) / 2 + subIndex * (width + gap), y: 33 - height, width, height }
  }))
})
</script>

<template>
  <button class="health-metric-card" :style="{ '--metric': style.color, '--tint': style.tint }" @click="$emit('open', code)">
    <span class="health-metric-label"><i><component :is="style.icon" :size="15" /></i><b>{{ metricName(code, catalog) }}</b><ChevronRight :size="15" /></span>
    <template v-if="latest">
      <span class="health-metric-number"><strong>{{ latest.value }}<template v-if="pair">/{{ pair.lower.value }}</template></strong><small>{{ unit }}</small></span>
      <span v-if="delta" class="health-metric-meta">较同条件上次 {{ delta }} {{ unit }}</span>
      <svg v-if="bars.length" class="health-sparkline" viewBox="0 0 140 36" aria-hidden="true">
        <rect v-for="(bar, index) in bars" :key="index" v-bind="bar" rx="3" fill="currentColor" :fill-opacity="code === 'bp' && index % 2 ? .48 : .9" />
      </svg>
      <span class="health-metric-meta health-metric-date">{{ latest.measured_at.slice(0, 10) }} · {{ latest.condition || '条件未注明' }}</span>
    </template>
    <template v-else>
      <span class="health-metric-empty">{{ code === 'bp' && records.some(row => ['sbp', 'dbp'].includes(row.code)) ? '已有单项记录' : '暂无记录' }}</span>
      <span class="health-metric-meta">查看详情</span>
    </template>
  </button>
</template>
