<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import type { MedicalReport } from './MedicalFolder.vue'
import { reportTitle } from '../report-labels'

type Candidate = {
  id: string
  document: string
  chapter: string
  excerpt: string
  reason: string
  similarity?: number | null
  rerank_score?: number
  cross_encoder_score?: number
  matches?: string[]
  evidence_types?: string[]
}
type Source = { id: string; document: string; chapter_path: string; source_url: string; local_pdf_url?: string; page?: string }
type DebugResult = {
  audit: { threshold?: number; retrieval_mode?: string; error?: string; candidate_count?: number; uncovered?: string[];
    ranking_used?: string; ranking_fallback?: string;
    query_lanes?: { scope: string; query: string }[]; recall?: Candidate[]; filtered_examples?: Candidate[]; joint_candidate?: string }
  sources: Source[]
  scope: { reports: number; subject_verified: boolean; history_rows: number; personal_sources: number }
  request_summary: { max_tokens?: number; message_count: number }
}

const props = defineProps<{ memberId: number; reports: MedicalReport[]; request: (path: string, options?: RequestInit) => Promise<any> }>()
const question = ref('')
const reportIds = ref<number[]>([])
const includeHistory = ref(false)
const includeHealthContext = ref(false)
const busy = ref(false)
const error = ref('')
const result = ref<DebugResult>()
const completedReports = computed(() => props.reports.filter(report => report.ocr_status === 'done'))
const candidates = computed(() => [...(result.value?.audit.recall || []), ...(result.value?.audit.filtered_examples || [])])
const reasons: Record<string, string> = {
  selected: '已进入上下文', eligible_not_selected: '通过门槛，排序或去重后未选中', below_threshold: '重排序未达门槛',
  no_direct_support: '片段缺少直接支持', bibliography: '参考文献列表', references: '参考列表或复习题',
  required_facts: '适用条件未确认', pediatric: '仅儿科', adult_only: '仅成人', maternal_or_female: '孕产或女性专题',
  male_only: '男性专题', risk_group_unspecified: '适用危险分层未确认', special_setting: '特殊场景',
  maternal_scope_unspecified: '妊娠适用条件未确认', adult_reference_values: '成人参考数值',
  different_document_topic: '文献主题不同', treatment_scope_unspecified: '用药场景未确认',
  dosing_scope_unspecified: '剂量或药物类别与问题无关',
  service_delivery: '服务组织方式与问题无关', layout_artifact: '页眉或标题解析异常',
  fibrosis_scope_unspecified: '肝纤维化分期场景未确认',
  learning_or_figure_caption: '学习目标或图注',
}
const types: Record<string, string> = {
  risk_enhancer: '风险增强', risk_stratification: '风险分层', clinical_threshold: '临床诊断界值',
  treatment_target: '治疗目标', population_reference: '人群参考标准',
  treatment_start: '开始治疗的条件',
}
let requestController: AbortController | undefined
onUnmounted(() => requestController?.abort())
async function runDebug() {
  if (busy.value || !question.value.trim()) return
  requestController = new AbortController()
  const signal = requestController.signal
  busy.value = true
  error.value = ''
  result.value = undefined
  try {
    result.value = await props.request('/members/' + props.memberId + '/assistant/rag-debug', {
      method: 'POST', signal, body: JSON.stringify({
        question: question.value.trim(), report_ids: reportIds.value,
        include_history: includeHistory.value,
        include_health_context: includeHealthContext.value,
      }),
    })
  } catch (e) {
    if (!signal.aborted) error.value = (e as Error).message
  } finally { busy.value = false }
}
</script>

<template>
  <section class="rag-debug" aria-label="RAG 检索调试">
    <form class="my-card rag-panel" @submit.prevent="runDebug">
      <h2>运行检索</h2>
      <label class="rag-question">问题或测试报告<textarea v-model="question" rows="4" maxlength="16000" required :disabled="busy" placeholder="例如：低密度脂蛋白和脂蛋白(a)如何用于评估风险？"></textarea></label>
      <fieldset v-if="completedReports.length">
        <legend>关联已识别报告（可选，最多 6 份）</legend>
        <div class="rag-report-options">
          <label v-for="report in completedReports" :key="report.id"><input v-model="reportIds" type="checkbox" :value="report.id" :disabled="busy || (reportIds.length >= 6 && !reportIds.includes(report.id))"><span>{{ report.report_date || '日期待确认' }} · {{ reportTitle(report) }}</span></label>
        </div>
      </fieldset>
      <label><input v-model="includeHistory" type="checkbox" :disabled="busy"> 包含该成员的相关历史指标</label>
      <label><input v-model="includeHealthContext" type="checkbox" :disabled="busy"> 包含相关目标、计划和已授权的健康记忆</label>
      <button type="submit" class="primary" :disabled="busy || !question.trim()">{{ busy ? '运行中…' : '运行本地检索' }}</button>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
    </form>

    <template v-if="result">
      <section class="my-card rag-panel">
        <h2>检索概况</h2>
        <p v-if="result.audit.error" class="error">检索异常 · {{ result.audit.error }}</p>
        <p v-else class="muted">{{ result.audit.retrieval_mode === 'hybrid' ? '全文 + 向量' : '全文检索' }} · 输出门槛 {{ result.audit.threshold ?? '—' }} · {{ result.audit.candidate_count ?? 0 }} 个候选</p>
        <p v-if="result.audit.ranking_used" class="muted">排序：{{ result.audit.ranking_used === 'rule' ? '医学证据规则' : result.audit.ranking_used }}<span v-if="result.audit.ranking_fallback"> · 学习精排模型不可用</span></p>

      </section>
      <section class="my-card rag-panel">
        <h2>召回与过滤</h2>
        <p v-if="result.audit.uncovered?.length" class="muted">缺少直接证据 · {{ result.audit.uncovered.join('、') }}</p>
        <p v-if="!candidates.length" class="muted">本次检索没有返回候选片段。</p>
        <details v-for="candidate in candidates" :key="candidate.id" class="rag-candidate">
          <summary><b>{{ candidate.id }} · {{ candidate.chapter }}</b><small>{{ reasons[candidate.reason] || candidate.reason }}</small></summary>
          <p>{{ candidate.document }}</p>
          <p class="muted">相似度 {{ candidate.similarity?.toFixed(3) ?? '—' }} · 重排 {{ candidate.rerank_score?.toFixed(3) ?? '—' }}<span v-if="candidate.matches?.length"> · {{ candidate.matches.join('、') }}</span></p>
          <p v-if="candidate.cross_encoder_score !== undefined" class="muted">学习精排分数 {{ candidate.cross_encoder_score.toFixed(3) }}</p>
          <p v-if="candidate.evidence_types?.length" class="muted">{{ candidate.evidence_types.map(type => types[type] || type).join('、') }}</p>
          <p>{{ candidate.excerpt }}</p>
        </details>
      </section>
      <section class="my-card rag-panel">
        <h2>所选公开证据</h2>
        <p v-if="!result.sources.length" class="muted">本次上下文没有文献片段。</p>
        <ul v-else class="rag-source-list"><li v-for="source in result.sources" :key="source.id"><a :href="source.local_pdf_url || source.source_url" target="_blank" rel="noopener noreferrer">{{ source.id }} · {{ source.document }}</a><small>{{ source.chapter_path }}{{ source.page ? ' · 页 ' + source.page : '' }}</small></li></ul>
        <p v-if="result.scope" class="muted">关联报告 {{ result.scope.reports }} 份 · 历史读数 {{ result.scope.history_rows }} 项 · 档案来源 {{ result.scope.personal_sources }} 项</p>
        <p v-if="result.request_summary?.max_tokens" class="muted">生成配置上限 {{ result.request_summary.max_tokens }} token</p>
      </section>
    </template>
  </section>
</template>

<style scoped>
.rag-debug { display:grid; gap:14px; max-width:920px; margin:0 auto }
.rag-panel { display:grid; gap:12px; min-width:0; padding:16px }
.rag-panel h2,.rag-panel p,.rag-panel pre,.rag-panel ul { margin:0 }
.rag-panel label { min-width:0; overflow-wrap:anywhere }
.rag-question { display:grid; gap:6px }
.rag-question textarea { width:100%; resize:vertical }
.rag-panel fieldset { min-width:0; border:1px solid #dedbef; border-radius:12px; padding:10px }
.rag-report-options { display:grid; gap:6px; max-height:140px; overflow:auto }
.rag-report-options label { display:flex; align-items:flex-start; gap:8px }
.rag-panel .primary { justify-self:start }
.rag-query-list,.rag-source-list { display:grid; gap:9px; padding:0; list-style:none }
.rag-query-list li,.rag-source-list li { display:grid; gap:3px; overflow-wrap:anywhere }
.rag-candidate { display:grid; overflow-wrap:anywhere; padding:10px; border:1px solid #dedbef; border-radius:12px; background:#fcfbff }
.rag-candidate summary { cursor:pointer }
.rag-candidate summary small { display:block; margin-top:4px; color:#514b6d }
.rag-candidate p,.rag-candidate pre { margin-top:7px }
.rag-candidate pre { max-height:420px; overflow:auto; white-space:pre-wrap; color:#2c294c; background:#f4f2fa; padding:12px; border-radius:8px }
.rag-answer { white-space:pre-wrap }
</style>
