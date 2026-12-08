<script setup lang="ts">
import { computed } from 'vue'

export type ReportDetails = {
  version: string
  readings: {
    id: string
    name: string
    value: number
    unit: string
    reference: string
    status: string
    report_id?: number | null
    condition?: string
    date?: string
    origin?: string
    original?: { 值: number; 单位: string }
  }[]
  calculations: { code: string; name: string; unit: string; from: string; to: string; delta: number
    percent_change: number | null; condition_limitation: boolean; method_limitation?: boolean }[]
  clinical_comparisons?: {
    id: string; measurement: string; source: string; purpose: string; scope: string; conditions: string
    missing: string[]
    comparison?: { operator: string; boundary: number; unit: string; met: boolean }
  }[]
}

const props = defineProps<{ details: ReportDetails }>()
const emit = defineEmits<{ citation: [id: string] }>()
const names = computed(() => new Map(props.details.readings.map(row => [row.id, row.name])))
const scopeLabels: Record<string, string> = { applicable: '适用条件已核对', conditional: '适用条件待核对', outside_scope: '超出此依据的适用范围' }
const groups = computed(() => {
  const reports = new Map<number | null, ReportDetails['readings']>()
  for (const row of props.details.readings) {
    const id = row.report_id ?? null
    if (!reports.has(id)) reports.set(id, [])
    reports.get(id)!.push(row)
  }
  return Array.from(reports, ([id, readings]) => ({ id, readings }))
})
const value = (input: number) => String(Number(input.toPrecision(7)))
</script>

<template>
  <details class="chat-report-source analysis-readings">
    <summary>全部报告读数与计算</summary>
    <section v-for="group in groups" :key="group.id ?? 'pasted'">
      <h4 v-if="group.id">报告 #{{ group.id }}<template v-if="group.readings[0]?.date"> · {{ group.readings[0].date }}</template></h4>
      <dl v-for="row in group.readings" :key="row.id" class="analysis-reading">
        <dt>{{ row.name }}</dt>
        <dd>
          <b>{{ value(row.value) }} {{ row.unit }}</b>
          <small>{{ row.status }}<template v-if="row.origin"> · {{ row.origin }}</template></small>
          <small v-if="row.reference">参考 {{ row.reference }} {{ row.unit }}</small>
          <small v-if="row.condition">{{ row.condition }}</small>
          <small v-if="row.original">原报告 {{ value(row.original.值) }} {{ row.original.单位 }}</small>
        </dd>
      </dl>
    </section>
    <section v-if="details.calculations.length">
      <h4>计算出的变化</h4>
      <p v-for="calculation in details.calculations" :key="`${calculation.code}:${calculation.from}:${calculation.to}`">
        {{ calculation.name }} {{ calculation.delta > 0 ? '+' : '' }}{{ value(calculation.delta) }} {{ calculation.unit }}
        <template v-if="calculation.percent_change !== null">（{{ value(calculation.percent_change) }}%）</template>
        <small v-if="calculation.condition_limitation || calculation.method_limitation">检测条件或方法需核对</small>
      </p>
    </section>
    <section v-if="details.clinical_comparisons?.length">
      <h4>临床依据与适用条件</h4>
      <p v-for="item in details.clinical_comparisons" :key="item.id">
        {{ names.get(item.measurement) }} · {{ scopeLabels[item.scope] }}
        <small>{{ item.conditions }}</small>
        <small v-if="item.missing.length">待核对 {{ item.missing.join('、') }}</small>
        <small v-if="item.comparison">{{ item.comparison.met ? '达到' : '未达到' }}该依据的数值条件
          {{ item.comparison.operator }} {{ value(item.comparison.boundary) }} {{ item.comparison.unit }}</small>
        <button class="text-link" type="button" @click="emit('citation', item.source)">查看依据 {{ item.source }}</button>
      </p>
    </section>
  </details>
</template>

<style scoped>
.analysis-readings section { display: grid; gap: .35rem; margin-top: .65rem }
.analysis-readings h4, .analysis-readings p { margin: 0 }
.analysis-reading { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: .4rem; margin: 0; padding: .4rem 0; border-top: 1px solid var(--line, #e8e3f0) }
.analysis-reading dd { display: grid; gap: .2rem; margin: 0; text-align: right }
.analysis-reading dt, .analysis-reading dd { overflow-wrap: anywhere }
.analysis-readings small { display: block; color: var(--muted, #625c71) }
</style>
