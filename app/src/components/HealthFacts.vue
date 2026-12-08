<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Plus } from 'lucide-vue-next'
import HealthFactCard from './HealthFactCard.vue'
import type { MedicalReport } from './MedicalFolder.vue'
import { reportTitle } from '../report-labels'
import {
  addLabels, factTitle, kindLabels, recordLabels, recordTypes, relationships, severityLabels, sourceLabels, statusLabels,
  type FactData, type FactKind, type FamilyLinkTarget, type HealthFact, type RecordType, type SourceKind,
} from './health-facts'

const props = defineProps<{
  memberId: number
  canWrite: boolean
  candidatesOnly?: boolean
  sourceMessageId?: number
  initialFactId?: number
  refreshKey?: number
  reports: MedicalReport[]
  request: (path: string, options?: RequestInit) => Promise<any>
}>()
const emit = defineEmits<{ openFact: [id: number]; openChat: [conversationId: number, messageId: number] }>()
const kinds = Object.keys(kindLabels) as FactKind[]
const manualSources: SourceKind[] = ['self_report', 'caregiver_report', 'report_reference']
const confirmedReports = computed(() => props.reports.filter(report => report.subject_status === 'confirmed'))
const facts = ref<HealthFact[]>([])
const history = ref<HealthFact[]>([])
const listError = ref('')
const dialogError = ref('')
const linkError = ref('')
const notice = ref('')
const savedFactId = ref<number>()
const showAllCandidates = ref(false)
const verified = ref(false)
const loading = ref(false)
const busy = ref(false)
const historyLoading = ref(false)
const dialog = ref<HTMLDialogElement>()
const sourcePath = `/members/${props.memberId}/health-facts`
const requestScope = new AbortController()
let refreshVersion = 0
let historyVersion = 0

type FactForm = {
  kind: FactKind
  recordType: RecordType
  data: FactData
  source: SourceKind | ''
  note: string
  reportId: string
  confirm: boolean
  applyToExisting: boolean
}
type FactDialog =
  | { type: 'edit'; fact?: HealthFact; form: FactForm }
  | { type: 'history'; fact: HealthFact }
  | { type: 'revoke'; fact: HealthFact }
  | { type: 'link-family'; fact: HealthFact; target: FamilyLinkTarget }
  | { type: 'family-state'; fact: HealthFact; active: boolean }
const popup = ref<FactDialog>()
const reason = ref('')
const confirmFamilyLink = ref(false)
const form = computed(() => popup.value?.type === 'edit' ? popup.value.form : undefined)
const allergyDetails = computed(() => form.value?.recordType === 'confirmed' || form.value?.recordType === 'suspected')
const dialogTitle = computed(() => {
  const current = popup.value
  if (!current) return ''
  if (current.type === 'history') return factTitle(current.fact) + '的修改历史'
  if (current.type === 'revoke') return (isCandidate(current.fact) ? '拒绝候选 · ' : '撤销') + factTitle(current.fact)
  if (current.type === 'link-family') return '另存到' + current.target.name + '的个人病史'
  if (current.type === 'family-state') return current.active ? '恢复家族病史' : '停用家族病史'
  return current.fact ? '核对与更正' + kindLabels[current.form.kind] : '新增' + kindLabels[current.form.kind]
})
const saveLabel = computed(() => {
  const action = popup.value
  if (action?.type === 'link-family') return '确认写入个人病史'
  if (action?.type === 'revoke') return isCandidate(action.fact) ? '确认拒绝候选' : '确认撤销记录'
  if (action?.type === 'family-state') return action.active ? '确认恢复' : '确认停用'
  return '保存记录'
})
const sourceOptions = computed(() => {
  const options = [...manualSources]
  if (form.value?.recordType === 'prescribed') options.push('reported_clinician_plan')
  if (popup.value?.type === 'edit' && popup.value.fact?.source.kind === 'ai_candidate') options.push('ai_candidate')
  return options
})
watch(() => form.value?.recordType, () => {
  if (form.value?.source === 'reported_clinician_plan' && form.value.recordType !== 'prescribed') {
    form.value.source = ''
  }
})
const current = computed(() => facts.value.filter(fact => fact.confirmation === 'confirmed' &&
  fact.data.status !== 'stopped' && fact.effective_state !== 'expired'))
const previous = computed(() => facts.value.filter(fact => (!props.candidatesOnly || fact.kind === 'family_history'
  || fact.source.kind === 'ai_candidate') &&
  (fact.confirmation === 'withdrawn' || fact.confirmation === 'inactive'
    || (fact.confirmation === 'confirmed' && (fact.data.status === 'stopped' || fact.effective_state === 'expired')))))
const historyTitle = computed(() => {
  if (props.candidatesOnly) return '历史候选与家族病史'
  if (previous.value.some(row => row.confirmation === 'inactive')) return '已停用与历史记录'
  return previous.value.some(row => row.effective_state === 'expired') ? '已停止、失效与撤销的记录' : '已停止与撤销的记录'
})
const candidates = computed(() => facts.value.filter(fact => fact.confirmation === 'pending'
  && (!props.candidatesOnly || isCandidate(fact))))
const visibleCandidates = computed(() => candidates.value.filter(fact =>
  !props.sourceMessageId || showAllCandidates.value || fact.source.message_id === props.sourceMessageId))
const confirmedFamily = computed(() => current.value.filter(fact => fact.kind === 'family_history'))
const isCandidate = (fact: HealthFact) => fact.confirmation === 'pending' && fact.source.kind === 'ai_candidate'
function openChat(conversationId: number, messageId: number) { emit('openChat', conversationId, messageId) }

async function focusFact(id?: number) {
  if (id === undefined || !verified.value) return
  await nextTick()
  const card = document.getElementById('health-fact-' + id)
  if (!card) return
  const details = card.closest('details')
  if (details) details.open = true
  card.focus({ preventScroll: true })
  card.scrollIntoView({ block: 'center' })
}
watch(() => props.initialFactId, focusFact)
watch(() => props.refreshKey, () => void refresh())

function request(path = '', options?: RequestInit) {
  return props.request(sourcePath + path, { ...options, signal: requestScope.signal })
}

function closeDialog() {
  dialog.value?.close()
  popup.value = undefined
  reason.value = ''
  confirmFamilyLink.value = false
  history.value = []
  historyLoading.value = false
  historyVersion++
  dialogError.value = ''
}

function failClosed(cause: unknown) {
  if (requestScope.signal.aborted) return
  verified.value = false
  facts.value = []
  closeDialog()
  const failure = cause as Error & { status?: number }
  if (failure.status === 403 || failure.status === 401) {
    listError.value = '当前账号无法查看这位成员的结构化档案。'
  } else {
    listError.value = '暂时无法读取档案，请重试。'
  }
}

async function readHistory(fact: HealthFact) {
  history.value = []
  historyLoading.value = true
  dialogError.value = ''
  const version = ++historyVersion
  try {
    const result = await request(`/${fact.id}/history`)
    if (version === historyVersion && !requestScope.signal.aborted) history.value = result.history
  } catch (cause) {
    if (version !== historyVersion || requestScope.signal.aborted) return
    const failure = cause as Error & { status?: number }
    if (failure.status === 403 || failure.status === 401) failClosed(failure)
    else dialogError.value = '暂时无法读取修改历史。'
  } finally {
    if (version === historyVersion) historyLoading.value = false
  }
}

async function refresh() {
  const version = ++refreshVersion
  loading.value = true
  listError.value = ''
  try {
    const result = await request()
    if (version !== refreshVersion || requestScope.signal.aborted) return
    facts.value = result.facts
    const action = popup.value
    if (action?.type === 'link-family') {
      const latest = facts.value.find(row => row.id === action.fact.id)
      if (latest?.revision !== action.fact.revision || latest.family_link?.status !== 'available'
          || latest.family_link.target?.id !== action.target.id) {
        closeDialog()
        linkError.value = '关联档案或权限已变化。请从更新后的家族病史重新核对。'
      }
    }
    if (popup.value?.type === 'history') await readHistory(popup.value.fact)
    if (!listError.value) verified.value = true
  } catch (cause) {
    if (version === refreshVersion) failClosed(cause)
  } finally {
    if (version === refreshVersion) loading.value = false
  }
}

function refreshOnReturn() {
  if (document.visibilityState !== 'visible') {
    verified.value = false
    refreshVersion++
    return
  }
  if (loading.value && verified.value) return
  verified.value = false
  void refresh()
}

function restorePage(event: PageTransitionEvent) {
  if (event.persisted) refreshOnReturn()
}

function openEdit(kind: FactKind, fact?: HealthFact) {
  reason.value = fact?.source.kind === 'ai_candidate' && fact.confirmation === 'pending' ? '核对对话提取候选' : ''
  popup.value = {
    type: 'edit',
    fact,
    form: {
      kind,
      recordType: fact?.record_type || recordTypes[kind][0]!,
      data: fact ? { ...fact.data } : kind === 'medication' ? { status: 'active' } : {},
      source: fact?.source.kind || 'self_report',
      note: fact?.source.note || '',
      reportId: fact?.source_available !== false && fact?.source.report_id ? String(fact.source.report_id) : '',
      confirm: false,
      applyToExisting: false,
    },
  }
  dialog.value?.showModal()
}

function seeHistory(fact: HealthFact) {
  popup.value = { type: 'history', fact }
  dialog.value?.showModal()
  void readHistory(fact)
}

function openRevoke(fact: HealthFact) {
  popup.value = { type: 'revoke', fact }
  dialog.value?.showModal()
}

function openFamilyLink(fact: HealthFact) {
  const target = fact.family_link?.status === 'available' ? fact.family_link.target : undefined
  if (!target || !props.canWrite) return
  linkError.value = ''
  popup.value = { type: 'link-family', fact, target }
  dialog.value?.showModal()
}

function openFamilyState(fact: HealthFact, active: boolean) {
  reason.value = ''
  popup.value = { type: 'family-state', fact, active }
  dialog.value?.showModal()
}

async function save() {
  const currentDialog = popup.value
  if (busy.value || !verified.value || !props.canWrite || !currentDialog || currentDialog.type === 'history') return
  if (currentDialog.type === 'link-family' && !confirmFamilyLink.value) return
  busy.value = true
  notice.value = ''
  savedFactId.value = undefined
  dialogError.value = ''
  try {
    const fact = currentDialog.fact
    if (currentDialog.type === 'link-family') {
      await props.request(`/members/${props.memberId}/health-memory/family-history/${currentDialog.fact.id}/target`, {
        method: 'POST',
        body: JSON.stringify({ revision: currentDialog.fact.revision, target_member_id: currentDialog.target.id, confirm: true }),
        signal: requestScope.signal,
      })
      notice.value = '已另存到亲属的个人病史。'
    } else if (currentDialog.type === 'family-state') {
      await request(`/${currentDialog.fact.id}/state`, {
        method: 'POST',
        body: JSON.stringify({ revision: currentDialog.fact.revision, active: currentDialog.active, reason: reason.value.trim() }),
      })
      notice.value = currentDialog.active ? '家族病史已恢复。' : '家族病史已停用，历史已保留。'
    } else if (currentDialog.type === 'revoke' && fact) {
      await request(`/${fact.id}/revoke`, {
        method: 'POST', body: JSON.stringify({ revision: fact.revision, reason: reason.value.trim() }),
      })
      notice.value = isCandidate(fact) ? '候选已拒绝，未写入当前档案。' : '记录已撤销，历史已保留。'
    } else if (currentDialog.type === 'edit') {
      const details = currentDialog.form
      if (!details.source) return
      const data = { ...details.data }
      if (details.kind === 'medication' && data.status !== 'stopped') delete data.end_date
      const body = {
        kind: fact ? undefined : details.kind,
        record_type: details.recordType,
        data: details.kind === 'allergy' && !allergyDetails.value ? {}
          : Object.fromEntries(Object.entries(data).filter(([, value]) => value !== '')),
        source: details.source === 'ai_candidate' ? undefined : {
          kind: details.source,
          report_id: details.source === 'report_reference' ? Number(details.reportId) : undefined,
          note: details.note.trim() || undefined,
        },
        confirm: details.confirm,
        revision: fact?.revision,
        reason: fact ? reason.value.trim() : undefined,
        apply_to_existing: details.confirm && details.applyToExisting ? true : undefined,
      }
      const saved = await request(fact ? `/${fact.id}` : '', { method: fact ? 'PUT' : 'POST', body: JSON.stringify(body) })
      if (props.candidatesOnly && details.confirm) savedFactId.value = saved.id
      notice.value = details.confirm && details.kind === 'family_history' ? '家族病史已保存。'
        : details.confirm ? '已保存确认的记录。' : '已保存为待确认记录。'
    }
    if (requestScope.signal.aborted) return
    closeDialog()
    await refresh()
  } catch (cause) {
    if (requestScope.signal.aborted) return
    const failure = cause as Error & { status?: number }
    if (currentDialog.type === 'link-family' && [403, 404, 409].includes(failure.status ?? 0)) {
      closeDialog()
      linkError.value = '关联档案或权限已变化。请从更新后的家族病史重新核对。'
      await refresh()
    } else if (failure.status === 403 || failure.status === 401) failClosed(failure)
    else dialogError.value = failure.status === 409 ? '档案已变化。请关闭后重新读取该记录，再提交本次更新。' : failure.message
    if (failure.status === 409) void refresh()
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void refresh().then(() => focusFact(props.initialFactId))
  window.addEventListener('focus', refreshOnReturn)
  window.addEventListener('pageshow', restorePage)
  document.addEventListener('visibilitychange', refreshOnReturn)
})
onBeforeUnmount(() => {
  requestScope.abort()
  closeDialog()
  window.removeEventListener('focus', refreshOnReturn)
  window.removeEventListener('pageshow', restorePage)
  document.removeEventListener('visibilitychange', refreshOnReturn)
})
</script>

<template>
  <section aria-labelledby="health-facts-heading" class="health-facts">
    <div class="archive-heading"><h2 id="health-facts-heading">{{ candidatesOnly ? 'AI 记忆候选' : '结构化健康档案' }}</h2></div>
    <p v-if="!verified && loading" class="my-card" role="status">正在核对档案访问权限…</p>
    <div v-if="listError" class="my-card">
      <p role="alert">{{ listError }}</p>
      <button class="secondary" type="button" @click="refresh">重新读取</button>
    </div>
    <template v-if="verified">
      <div v-if="notice" class="message success" role="status">
        {{ notice }}
        <button v-if="savedFactId" type="button" class="text-link" @click="emit('openFact', savedFactId)">查看已确认档案</button>
      </div>
      <p v-if="linkError" class="error" role="alert">{{ linkError }}</p>
      <section v-for="kind in candidatesOnly ? [] : kinds" :key="kind" class="my-card fact-group" :aria-label="kindLabels[kind]">
        <header class="group-heading">
          <h3>{{ kindLabels[kind] }}</h3>
          <button v-if="canWrite" type="button" class="secondary" @click="openEdit(kind)"><Plus :size="16" />新增{{ addLabels[kind] }}</button>
        </header>
        <p v-if="kind === 'medication'" class="help">这里记录实际服用情况和医嘱方案。健康计划中的用药提醒在生活计划查看。</p>
        <p v-if="kind === 'allergy'" class="help">确认表示核对了填报内容。反应和程度以所记录的信息为准。</p>
        <HealthFactCard v-for="fact in current.filter(row => row.kind === kind)" :key="fact.id" :fact="fact" :member-id="memberId" :can-write="canWrite"
          @edit="openEdit(kind, $event)" @history="seeHistory" @revoke="openRevoke" @link-family="openFamilyLink" @family-state="openFamilyState" @open-chat="openChat" />
        <p v-if="!current.some(row => row.kind === kind)" class="help">
          {{ kind === 'medication' ? '尚无当前用药记录。' : kind === 'allergy' ? '过敏情况未知，尚无已确认的填报。' : '尚无已确认的记录。' }}
        </p>
      </section>
      <button v-if="sourceMessageId && candidates.length" type="button" class="text-link" @click="showAllCandidates = !showAllCandidates">
        {{ showAllCandidates ? '只看这条对话的候选' : '查看全部待确认候选' }}
      </button>
      <details v-if="visibleCandidates.length" :open="candidatesOnly || undefined" class="my-card fact-group">
        <summary>待确认记录（{{ visibleCandidates.length }}）</summary>
        <p class="help">请核对成员、来源和内容。确认后可在结构化档案中查询。</p>
        <HealthFactCard v-for="fact in visibleCandidates" :key="fact.id" :fact="fact" :member-id="memberId" :can-write="canWrite"
          @edit="openEdit(fact.kind, $event)" @history="seeHistory" @revoke="openRevoke" @open-chat="openChat" />
      </details>
      <p v-if="candidatesOnly && !visibleCandidates.length" class="help">{{ sourceMessageId && !showAllCandidates ? '这条对话暂无待核对的候选。' : '暂无待核对的 AI 候选。' }}</p>
      <section v-if="candidatesOnly && confirmedFamily.length" class="my-card fact-group" aria-label="已确认家族病史">
        <header class="group-heading"><h3>已确认家族病史</h3></header>
        <HealthFactCard v-for="fact in confirmedFamily" :key="fact.id" :fact="fact" :member-id="memberId" :can-write="canWrite"
          @edit="openEdit(fact.kind, $event)" @history="seeHistory" @revoke="openRevoke" @link-family="openFamilyLink" @family-state="openFamilyState" @open-chat="openChat" />
      </section>
      <details v-if="previous.length" class="my-card fact-group">
        <summary>{{ historyTitle }}（{{ previous.length }}）</summary>
        <HealthFactCard v-for="fact in previous" :key="fact.id" :fact="fact" :member-id="memberId" :can-write="canWrite"
          @edit="openEdit(fact.kind, $event)" @history="seeHistory" @revoke="openRevoke" @family-state="openFamilyState" @open-chat="openChat" />
      </details>
    </template>

    <dialog ref="dialog" class="fact-dialog" aria-labelledby="health-fact-dialog-title" @cancel.prevent="closeDialog">
      <h3 id="health-fact-dialog-title">{{ verified ? dialogTitle : '正在校验访问权限' }}</h3>
      <p v-if="dialogError" class="error" role="alert">{{ dialogError }}</p>
      <template v-if="verified && popup?.type === 'history'">
        <p class="help">每个版本保留当时的填报和更正依据。</p>
        <p v-if="historyLoading" role="status">正在读取版本…</p>
        <HealthFactCard v-for="fact in history" :key="fact.revision" :fact="fact" :member-id="memberId" version-view @open-chat="openChat" />
      </template>
      <form v-else-if="verified && form && canWrite" id="health-fact-form" @submit.prevent="save">
        <label>记录类型
          <select v-model="form.recordType">
            <option v-for="type in recordTypes[form.kind]" :key="type" :value="type">{{ recordLabels[type] }}</option>
          </select>
        </label>
        <template v-if="form.kind === 'medication'">
          <label>药品名称<input v-model.trim="form.data.name" required maxlength="120"></label>
          <div class="fact-form-grid">
            <label>剂量<input v-model.trim="form.data.dose" maxlength="32"></label>
            <label>剂量单位<input v-model.trim="form.data.unit" maxlength="24"></label>
            <label>使用频率<input v-model.trim="form.data.frequency" maxlength="80"></label>
            <label>用药途径<input v-model.trim="form.data.route" maxlength="48"></label>
            <label>开始时间<input v-model.trim="form.data.start_date" placeholder="年、年月或年月日" maxlength="10" aria-describedby="fact-date-hint"></label>
            <label>记录状态<select v-model="form.data.status"><option v-for="(label, value) in statusLabels" :key="value" :value="value">{{ label }}</option></select></label>
          </div>
          <label v-if="form.data.status === 'stopped'">停止时间<input v-model.trim="form.data.end_date" maxlength="10" placeholder="年、年月或年月日" aria-describedby="fact-date-hint"></label>
          <p id="fact-date-hint" class="help">日期可填 2026、2026-11 或 2026-11-30。时间不清楚可以留空。</p>
        </template>
        <template v-else-if="allergyDetails">
          <label>过敏原<input v-model.trim="form.data.name" required maxlength="120"></label>
          <label>反应表现<textarea v-model.trim="form.data.reaction" maxlength="300" rows="2"></textarea></label>
          <div class="fact-form-grid">
            <label>发生时间<input v-model.trim="form.data.occurred_on" maxlength="10" placeholder="如 2026-11，不清楚可留空"></label>
            <label>当时反应程度<select v-model="form.data.severity"><option :value="undefined">待补充</option><option v-for="(label, value) in severityLabels" :key="value" :value="value">{{ label }}</option></select></label>
          </div>
        </template>
        <template v-else-if="form.kind !== 'allergy'">
          <label>记录名称<input v-model.trim="form.data.name" required maxlength="120"></label>
          <label v-if="form.kind === 'family_history'">亲属关系
            <select v-model="form.data.relationship">
              <option value="">关系未注明</option>
              <option v-for="relationship in relationships" :key="relationship">{{ relationship }}</option>
            </select>
          </label>
          <label>事件或开始时间<input v-model.trim="form.data.occurred_on" maxlength="10" placeholder="如 2026-11，可留空"></label>
          <label>补充说明<textarea v-model.trim="form.data.detail" rows="2" maxlength="300"></textarea></label>
          <label>有效至（可选）<input v-model="form.data.valid_until" type="date"></label>
        </template>
        <p v-if="popup?.type === 'edit' && popup.fact?.source.quote && popup.fact.source.origin !== 'family_history_link'" class="help">
          对话原句 · {{ popup.fact.source.quote }}
        </p>
        <p v-if="form.kind === 'family_history'" class="help">这一步保存当前成员的家族病史。如需写入亲属的个人病史，请另行确认。</p>
        <label>信息来源<select v-model="form.source" required><option value="" disabled>请选择来源</option><option v-for="source in sourceOptions" :key="source" :value="source">{{ sourceLabels[source] }}</option></select></label>
        <label v-if="form.source === 'report_reference'">同一成员的报告原件
          <select v-model="form.reportId" required>
            <option disabled value="">选择已核对受检者的报告</option>
            <option v-if="form.reportId && !confirmedReports.some(report => String(report.id) === form?.reportId)" :value="form.reportId">原件当前不可用，请重新选择</option>
            <option v-for="report in confirmedReports" :key="report.id" :value="String(report.id)">{{ reportTitle(report) }} · {{ report.report_date || '日期待确认' }}</option>
          </select>
        </label>
        <p v-if="form.source === 'report_reference'" class="help">关联原件可追溯来源。填报内容仍需按原件核对。</p>
        <label>来源说明<textarea v-model.trim="form.note" maxlength="240" rows="2" :disabled="form.source === 'ai_candidate'"></textarea></label>
        <label v-if="popup?.type === 'edit' && popup.fact">变更原因<input v-model.trim="reason" required maxlength="300"></label>
        <label v-if="popup?.type === 'edit' && popup.fact?.source.kind === 'ai_candidate' && popup.fact.source.target_fact_id" class="check-row">
          <input v-model="form.applyToExisting" type="checkbox">更新关联的实际用药档案 #{{ popup.fact.source.target_fact_id }}
        </label>
        <label class="check-row"><input v-model="form.confirm" type="checkbox">我已核对来源和记录内容</label>
      </form>
      <form v-else-if="verified && popup?.type === 'revoke' && canWrite" id="health-fact-form" @submit.prevent="save">
        <p>撤销后，此记录将移入历史。用药记录的撤销只影响档案。</p>
        <label>{{ isCandidate(popup.fact) ? '拒绝原因' : '撤销原因' }}<input v-model.trim="reason" required maxlength="300"></label>
      </form>
      <form v-else-if="verified && popup?.type === 'link-family' && canWrite" id="health-fact-form" @submit.prevent="save">
        <p>将「{{ factTitle(popup.fact) }}」另存到 <strong>{{ popup.target.name }}</strong> 的个人病史。来源记为家人转述，临床核验状态为未核验。</p>
        <label class="check-row"><input v-model="confirmFamilyLink" type="checkbox" required>我同意将这条信息写入该成员档案</label>
      </form>
      <form v-else-if="verified && popup?.type === 'family-state' && canWrite" id="health-fact-form" @submit.prevent="save">
        <p v-if="popup.active">恢复「{{ factTitle(popup.fact) }}」后，亲属档案中的关联记录仍需单独核对。</p>
        <p v-else>「{{ factTitle(popup.fact) }}」将移到历史。由它另存的个人病史会提示核对来源。</p>
        <label>变更原因<input v-model.trim="reason" required maxlength="300"></label>
      </form>
      <footer>
        <button type="button" class="secondary" :disabled="busy" @click="closeDialog">关闭</button>
        <button v-if="verified && canWrite && popup && popup.type !== 'history'" form="health-fact-form" type="submit" class="primary"
          :disabled="busy || (popup.type === 'link-family' && !confirmFamilyLink)">
          {{ saveLabel }}
        </button>
      </footer>
    </dialog>
  </section>
</template>

<style scoped>
.health-facts { display:grid; gap:10px; }
.fact-group { display:grid; gap:10px; padding:16px; }
.fact-group .group-heading { display:flex; align-items:center; justify-content:space-between; gap:8px; margin:0; }
.group-heading h3,.fact-dialog h3 { margin:0; }
.group-heading h3 { font-size:16px; }
.group-heading button { min-height:38px; padding:6px 10px; flex:none; font-size:13px; }
.help { font-size:13px; margin:0; color:#514c68; }
details.fact-group>summary { cursor:pointer; font-weight:600; color:#34325a; }
details.fact-group[open]>summary { margin-bottom:3px; }
details.fact-group[open]>.fact-card { margin-top:8px; }
.fact-dialog { width:min(540px, calc(100vw - 26px)); max-height:calc(100dvh - 24px); box-sizing:border-box; border:1px solid #dce4f4; border-radius:16px; background:#fff; color:#17123f; padding:16px; overflow:auto; }
.fact-dialog::backdrop { background:#252b486e; }
.fact-dialog form { display:grid; gap:10px; margin-top:14px; }
.fact-dialog form :is(input:not([type="checkbox"]),select,textarea) { width:100%; box-sizing:border-box; min-width:0; }
.fact-form-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
.fact-dialog .check-row { display:flex; flex-direction:row; align-items:center; }
.fact-dialog .check-row input { margin:0; min-width:18px; min-height:18px; }
.fact-dialog footer { display:flex; justify-content:flex-end; gap:8px; margin-top:14px; }
.fact-dialog>.fact-card { margin-top:8px; }
@media (max-width:420px) {
  .fact-dialog :is(input:not([type="checkbox"]),select,textarea) { font-size:16px; }
  .fact-group .group-heading button,.fact-dialog footer button { min-height:44px; }
}
</style>
