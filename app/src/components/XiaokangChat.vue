<script setup lang="ts">
import AgentInbox from './AgentInbox.vue'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import MarkdownMessage from './MarkdownMessage.vue'
import ReportAnalysisDetails from './ReportAnalysisDetails.vue'
import type { ReportDetails } from './ReportAnalysisDetails.vue'
import { ArrowUp, Plus, MessageCircle, FileHeart, FileText, Activity, CalendarCheck, HeartPulse, Menu, ChevronDown, X, Square, SquarePen, Search, Pencil, Check, Copy, ImagePlus } from 'lucide-vue-next'
import type { MedicalReport } from './MedicalFolder.vue'
import MemberAvatar from './MemberAvatar.vue'
import { reportTitle } from '../report-labels'
import { isFamilyHistoryStatement } from '../memory-category'
import { chatStreamType, createReplyReveal, readChatReply, type ReportStage } from '../chat-stream'

type Attachment = { report_id: number; name: string; mime: string; url: string }
type KnowledgeSource = { id: string; title: string; summary: string; excerpt?: string; excerpt_kind?: 'original' | 'summary'; publisher: string; url: string; source_url?: string; section: string; chapter_path?: string; audience: string; version: string; document?: string; page?: string; physical_page?: number; printed_page?: string; local_pdf_url?: string | null; published_on?: string; published_year?: number; applicability?: string; rights?: string }
type ReportSource = { id: string; report_id: number; date: string | null }
type AutoAnalysis = 'recognizing' | 'queued' | 'processing' | 'blocked' | 'stopped' | 'failed'
type AnalysisAttempt = {
  id: number; started_at: string; generating_at: string | null; checking_at: string | null
  finished_at: string | null; result: 'done' | 'failed' | 'stopped' | null; reason: string | null
}
type ReportSkill = 'compare-reports' | 'prepare-followup'
type FollowupOption = { id: number; title: string; due_date: string; state: string }
type ComparisonTask = {
  state: 'running' | 'waiting_reports' | 'done' | 'failed' | 'interrupted'
  destination: string; report_ids: number[]; skill_version: string; skill_name?: ReportSkill
  followup_id?: number; followup_stale?: boolean
  trace: { at: string; state: string; steps: { tool: string; ok: boolean }[]; fallback: boolean
    context?: { peak_bytes: number; omitted_turns: number }; ranking?: string }[]
}
type InvestigationTask = {
  state: 'running' | 'waiting_answer' | 'done' | 'failed' | 'interrupted'
  destination: string; question?: string | null
  trace: { at: string; state: string; steps: { tool: string; ok: boolean; count?: number }[]; fallback: boolean }[]
}
type FactSource = { id: string; name: string; subject: string; source_kind: string; clinical_review: string; occurred_on?: string; recorded_at?: string }
type MeasurementSource = { record_id: number; report_id: number | null; name: string; value: number; unit: string; date: string; condition: string; evidence_type: string }
type Message = { id: number; role: 'user' | 'assistant'; content: string; mode?: string; report_details?: ReportDetails; evidence_origin?: 'pasted_report'; knowledge_mode?: 'hybrid' | 'lexical'; knowledge_notice?: string; incomplete?: string; analysis_status?: 'failed'; failure_message?: string; trace_id?: string; report_id?: number; report_ids?: number[]; report_comparison?: string; created_at?: string | null; attachments?: Attachment[]; knowledge_sources?: KnowledgeSource[]; report_sources?: ReportSource[]; fact_sources?: FactSource[]; required_scope?: string; measurement_sources?: MeasurementSource[]; local_only?: boolean; uploading?: boolean; upload_receipt?: boolean; auto_analysis?: AutoAnalysis; auto_analysis_note?: string; analysis_attempts?: AnalysisAttempt[]; analysis_upload_message_id?: number; analysis_stale?: boolean; changed_report_ids?: number[]; comparison_task?: ComparisonTask; investigation_task?: InvestigationTask; memory_proposal?: { content: string; too_long: boolean; saved: boolean; state: string | null } }
const comparisonToolNames: Record<string, string> = {
  load_skill: '加载比较技能', read_selected_reports: '查看所选报告',
  compare_measurements: '对照指标', search_guidelines: '检索已审指南', read_knowledge_source: '核对指南原文与表格', unknown: '未知工具',
  read_followup: '核对已选复查安排', read_related_history: '核对相关历史测量',
  read_health_context: '核对已授权档案', ask_clarification: '补充关键条件',
}
const analysisReasons: Record<string, string> = {
  interrupted: '服务重启，解读已中断',
  stopped_by_user: '已停止',
  permission_changed: '资料访问权限已变化',
  evidence_changed: '报告或参考资料已更新',
  model_destination_changed: '解读服务已变更，请重新确认发送范围',
  configuration: '解读服务暂不可用',
  api_timeout: '解读服务响应超时',
  source_check: '未通过依据核对',
  medical_safety: '未通过医学安全核对',
}
function attemptResult(attempt: AnalysisAttempt) {
  if (attempt.result === 'done') return '已完成'
  if (attempt.reason && analysisReasons[attempt.reason]) return analysisReasons[attempt.reason]
  if (attempt.result === 'failed') return '解读未完成'
  if (attempt.result === 'stopped') return '已停止'
  return '进行中'
}
type Chat = { id: number; title: string; created_at: string; updated_at: string }
const props = defineProps<{
  memberId: number
  memberName: string
  memberRelation?: string
  loading: boolean
  canRead: boolean
  canSupervise: boolean
  canWrite: boolean
  canManage: boolean
  reports: MedicalReport[]
  requestedReport: number | null
  sourceTarget?: { conversationId: number; messageId: number }
  request: (path: string, options?: RequestInit) => Promise<any>
  requestResponse: (path: string, options?: RequestInit) => Promise<Response>
}>()
const emit = defineEmits<{
  navigate: [page: string]
  members: []
  record: []
  uploaded: []
  analyzed: []
  openReport: [id: number]
  openFollowups: []
  openWeeklyReview: [week: string, cardId: number]
  openMemoryExtraction: [messageId: number]
  sourceOpened: []
  openFact: [id: number]
  startPlan: [text: string, localOnly: boolean, messageId: number]
}>()
const messages = ref<Message[]>([])
function reportFailure(message: Message) {
  if (message.role !== 'assistant' || message.mode !== 'archive') return
  const local = message.content.startsWith('AI 解读未完成')
  if (message.analysis_status !== 'failed' && !local && !message.content.startsWith('以下是基础 OCR 结果，完整医学解读尚未生成。')) return
  const [body, reason] = message.content.split('\n\n医学解读未完成：')
  let details = body?.split('\n\n').slice(1).join('\n\n') || ''
  let comparison = message.report_comparison
  if (details.startsWith('### 一起看这几份报告')) {
    const boundary = details.indexOf('\n\n### 报告 #')
    comparison = boundary === -1 ? details : details.slice(0, boundary)
    details = boundary === -1 ? '' : details.slice(boundary + 2)
  }
  return { comparison, details, reason: message.failure_message || reason, trace: message.trace_id }
}
function messageReportIds(message: Message) {
  return message.report_ids?.length ? message.report_ids : (message.report_id ? [message.report_id] : [])
}
function isReportUpload(message: Message) {
  return message.mode === 'report_upload' || message.mode === 'report_auto_upload'
}
function analysisPending(message: Message) {
  return message.auto_analysis === 'recognizing' || message.auto_analysis === 'queued' || message.auto_analysis === 'processing'
}
function publicationYear(source: KnowledgeSource) {
  return source.published_year || source.published_on?.slice(0, 4) || source.version?.match(/\b(?:19|20)\d{2}\b/)?.[0]
}
function sourceCitationTitle(source: KnowledgeSource) {
  return [source.document || source.title, publicationYear(source), source.section,
    source.printed_page ? `第 ${source.printed_page} 页` : source.physical_page ? `PDF 第 ${source.physical_page} 页` : '']
    .filter(Boolean).join(' · ')
}
function citations(message: Message) {
  const sources: Record<string, { label: string; title: string; target: string }> = {}
  for (const [index, source] of (message.knowledge_sources || []).entries()) {
    sources[source.id] = { label: `文献 ${index + 1}`, title: sourceCitationTitle(source), target: citationTarget(message.id, source.id) }
  }
  for (const source of message.report_sources || []) {
    const label = source.date ? `报告 ${source.date}` : '报告'
    sources[source.id] = { label, title: label, target: citationTarget(message.id, source.id) }
  }
  for (const source of message.fact_sources || []) {
    sources[source.id] = { label: '健康档案', title: `${source.subject} · ${source.name}`, target: citationTarget(message.id, source.id) }
  }
  return sources
}
const factSourceLabels: Record<string, string> = { self_report: '档案成员自述', caregiver_report: '家属或照护者转述',
  reported_clinician_plan: '填报人转述医嘱', report_reference: '关联报告，需按原件核对', ai_candidate: '原对话填报，经用户确认' }
function sourceReportIds(message: Message) {
  return [...new Set([...messageReportIds(message), ...(message.report_sources || []).map(source => source.report_id)])]
}
function reportCitationTarget(message: Message, reportId: number) {
  const source = message.report_sources?.find(source => source.report_id === reportId)
  return source ? citationTarget(message.id, source.id) : undefined
}
function citationTarget(messageId: number, id: string) {
  return `chat-evidence-${messageId}-${id}`
}
function answerModeLabel(message: Message) {
  if (message.evidence_origin === 'pasted_report') {
    return message.mode === 'model' ? 'AI 解读 · 粘贴的报告文字' : '本地整理 · 粘贴的报告文字'
  }
  if (message.mode === 'model') return messageReportIds(message).length ? 'AI 解读 · 基于报告数据' : 'AI 生成'
  if (message.mode === 'memory') return '本地健康记忆'
  if (message.mode === 'knowledge') return '本地知识库'
  if (message.mode === 'out_of_scope') return '服务范围'
  if (message.mode === 'local_privacy') return '本地隐私'
  if (['health_statement', 'health_correction', 'health_uncertainty'].includes(message.mode || '')) return '本次对话'
  if (message.mode === 'plan_create' || message.mode === 'plan_unavailable') return '计划向导'
  if (message.mode === 'plan_lookup') return '已有计划'
  return '依据已保存档案整理'
}
function showCitation(messageId: number, id: string) {
  const target = document.getElementById(citationTarget(messageId, id))
  const details = target?.closest('details')
  if (!target || !details) return
  details.open = true
  target.focus({ preventScroll: true })
  target.scrollIntoView({ block: 'nearest' })
}
const knowledgePagePreview = ref('')
function previewKnowledgePage(messageId: number, sourceId: string) {
  const target = citationTarget(messageId, sourceId)
  knowledgePagePreview.value = knowledgePagePreview.value === target ? '' : target
}
function knowledgePreviewUrl(source: KnowledgeSource) {
  if (!source.local_pdf_url) return
  const url = new URL(source.local_pdf_url, window.location.origin)
  url.hash = ''
  url.searchParams.set('preview', 'true')
  return url.pathname + url.search
}
const copyState = ref<{ messageId: number; status: 'copied' | 'failed' } | null>(null)
let copyStateTimer: ReturnType<typeof setTimeout> | undefined
const sourceReports = ref<Record<number, MedicalReport>>({})
const sourceErrors = ref<Record<number, string>>({})
const sourceLoading = ref<Record<number, boolean>>({})
async function loadReportSource(event: Event, reportId: number) {
  if (!(event.target as HTMLDetailsElement).open || sourceLoading.value[reportId]) return
  const member = props.memberId
  sourceLoading.value[reportId] = true
  sourceErrors.value[reportId] = ''
  try {
    const report = await props.request(`/members/${member}/reports/${reportId}`)
    if (member === props.memberId) sourceReports.value[reportId] = report
  } catch {
    if (member === props.memberId) sourceErrors.value[reportId] = '明细加载失败，请重新展开重试。'
  } finally {
    if (member === props.memberId) sourceLoading.value[reportId] = false
  }
}
watch(() => props.memberId, () => {
  sourceReports.value = {}
  sourceErrors.value = {}
  sourceLoading.value = {}
})
const chats = ref<Chat[]>([])
const activeChat = ref<number | null>(null)
const historyOpen = ref(false)
const historyPanel = ref<HTMLElement>()
const historyTrigger = ref<HTMLButtonElement>()
watch(historyOpen, async open => {
  await nextTick()
  if (open) historyPanel.value?.querySelector<HTMLButtonElement>('header button')?.focus()
  else historyTrigger.value?.focus({ preventScroll: true })
})
const historyLoading = ref(false)
const search = ref('')
const editingChat = ref<number | null>(null)
const editTitle = ref('')
const activeTitle = computed(() => chats.value.find(chat => chat.id === activeChat.value)?.title || '新对话')
const visibleChats = computed(() => chats.value.filter(chat => chat.title.toLowerCase().includes(search.value.trim().toLowerCase())))
const groupedChats = computed(() => {
  const today = dayFormat.format(new Date())
  const yesterday = dayFormat.format(new Date(Date.now() - 86400000))
  const groups: { label: string; chats: Chat[] }[] = []
  for (const chat of visibleChats.value) {
    const day = dayFormat.format(new Date(chat.updated_at))
    const label = day === today ? '今天' : day === yesterday ? '昨天' : day.slice(0, 7).replace('-', ' 年 ') + ' 月'
    let group = groups.find(group => group.label === label)
    if (!group) { group = { label, chats: [] }; groups.push(group) }
    group.chats.push(chat)
  }
  return groups
})
const input = ref('')
const sending = ref(false)
const sendingReport = ref(false)
const sendingWithAI = ref(false)
const draftReply = ref('')
const reportStage = ref<ReportStage>()
const revealingSavedReply = ref(false)
const interruptedSend = ref<{ userId: number; replyId: number; content: string; reportIds: number[]; useAI: boolean
  investigationRequestId?: string; choice?: AnalysisChoice }>()
type ActiveReply = { controller: AbortController; reveal: ReturnType<typeof createReplyReveal>; stopRequested: boolean; timedOut: boolean; timeout?: number }
let activeReply: ActiveReply | undefined

function stopReply() {
  if (!activeReply) return
  if (revealingSavedReply.value) {
    activeReply.reveal.showAll()
    return
  }
  activeReply.stopRequested = true
  activeReply.controller.abort()
  activeReply.reveal.stop()
}
function discardActiveReply() {
  const reply = activeReply
  activeReply = undefined
  clearTimeout(reply?.timeout)
  reply?.controller.abort()
  reply?.reveal.stop()
  sending.value = false
  sendingReport.value = false
  sendingWithAI.value = false
  revealingSavedReply.value = false
  reportStage.value = undefined
  draftReply.value = ''
}
function retryInterruptedSend() {
  const attempt = interruptedSend.value
  if (!attempt) return
  if (attempt.useAI) {
    return requestReportAnalysis(attempt.content, attempt.reportIds, true)
  }
  return send(attempt.content, attempt.reportIds)
}
const retryReports = ref<number[]>([])
const reportPicker = ref(false)
const reportChoices = ref<number[]>([])
const reportTask = ref<{ messageId: number; question: string; count: number | null } | null>(null)
const pickingForReview = computed(() => !!reportTask.value && mentionsOcrError(reportTask.value.question))
const pickerReports = computed(() => [...props.reports].sort((a, b) => (b.report_date || '').localeCompare(a.report_date || '') || b.id - a.id))
const chosenReports = computed(() => reportChoices.value.map(id => props.reports.find(report => report.id === id)))
const selectionTarget = computed(() => reportTask.value?.count ? Math.min(reportTask.value.count, 6) : null)
const canAnalyzeSelection = computed(() => reportChoices.value.length > 0
  && (!selectionTarget.value || reportChoices.value.length === selectionTarget.value)
  && chosenReports.value.every(report => report?.ocr_status === 'done'))
const selectionWaiting = computed(() => chosenReports.value.some(report => !report || ['queued', 'processing', 'analyzing'].includes(report.ocr_status)))
const selectionFailed = computed(() => chosenReports.value.some(report => report?.ocr_status === 'failed'))
const unavailableChoices = computed(() => reportChoices.value.filter(id => !props.reports.some(report => report.id === id)))
const reportLabel = (report: MedicalReport) => `${report.report_date || '日期待确认'} · ${report.test_name ? reportTitle(report) : report.name}`
function mentionsOcrError(question: string) {
  return /(?:OCR|识别|读数|提取|项目名|数值|数字|单位|小数点|参考范围|参考区间|这一项|那一项|这行|那行).{0,14}(?:错[了的]|错误|出错|有错|有误|不对|不准|错位|串行|串列|对不上|弄反)/i.test(question)
}
function focusedReportIds() {
  for (const message of messages.value.slice(-12).reverse()) {
    if (message.upload_receipt) continue
    const ids = messageReportIds(message)
    if (ids.length) return ids
    if (message.role === 'assistant' && message.mode !== 'archive_hint' && !message.content.startsWith('我是小康，可以帮你查看家庭健康档案')) break
  }
  return []
}
function requestedCount(question: string) {
  const match = question.match(/(?<![第\d一二两三四五六七八九十])([1-9]\d*|[一二两三四五六七八九十])\s*[份个张]\s*(?:体检|检查|检验|化验)?\s*(?:报告|单|结果)/)
  if (match) return Number(match[1]) || ({ 一: 1, 二: 2, 两: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10 } as Record<string, number>)[match[1]!] || null
  return /对比|比较|这两|这俩/.test(question) ? 2 : null
}
function openReportPicker(message: Message) {
  if (reportTask.value?.messageId !== message.id) {
    const index = messages.value.findIndex(row => row.id === message.id)
    const question = messages.value.slice(0, index).reverse().find(row => row.role === 'user' && row.content.trim())?.content || '帮我解读体检报告'
    reportTask.value = { messageId: message.id, question, count: requestedCount(question) }
    reportChoices.value = []
  }
  reportPicker.value = true
  showTools.value = false
}
function retryReportAnalysis(message: Message, requireModel = false) {
  const index = messages.value.findIndex(row => row.id === message.id)
  const ids = messageReportIds(message)
  if (index < 0 || !ids.length) return
  const previous = message.analysis_upload_message_id
    ? messages.value.find(row => row.id === message.analysis_upload_message_id && row.role === 'user')
    : messages.value.slice(0, index).reverse().find(row => row.role === 'user')
  const question = previous?.role === 'user' && !previous.content.startsWith('上传报告「')
    ? previous.content : '请解读所选体检报告'
  void requestReportAnalysis(question, ids, requireModel)
}
function closeReportPicker() {
  reportPicker.value = false
}
function resetReportTask() {
  closeReportPicker()
  reportTask.value = null
  reportChoices.value = []
  retryReports.value = []
}
function uploadForReportTask(message?: Message) {
  if (message) openReportPicker(message)
  uploadInput.value?.click()
}
async function submitReportChoice() {
  if (!canAnalyzeSelection.value || !reportTask.value || sending.value || uploading.value || historyLoading.value || props.loading || !props.canRead) return
  const task = reportTask.value
  const ids = [...reportChoices.value]
  closeReportPicker()
  const succeeded = pickingForReview.value || replyMode.value === 'local'
    ? await send(task.question, ids) : await requestReportAnalysis(task.question, ids)
  if (succeeded && reportTask.value === task) resetReportTask()
  else if (reportTask.value === task) reportPicker.value = true
}
const uploading = ref(false)
const uploadInput = ref<HTMLInputElement>()
const pendingFiles = ref<{ file: File; url: string }[]>([])
let pendingUpload: { token: string; text: string } | undefined
const uploadedIds = ref<number[]>([])
const uploadSummary = ref('')
const error = ref('')
const modelStatus = ref('正在读取模型状态')
const initialModelStatusLoading = ref(true)
const consentDialog = ref<HTMLDialogElement>()
const comparisonDialog = ref<HTMLDialogElement>()
const comparisonDraft = ref<{ requestId: string; messageId?: number; question: string; ids: number[]; destination: string
  skill: ReportSkill; followupId: number | null }>()
const followupOptions = ref<FollowupOption[]>([])
const comparisonBusy = ref(false)
const comparisonReports = computed(() => props.reports.filter(report => report.ocr_status === 'done'))
function comparisonRequestId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6]! & 15) | 64
  bytes[8] = (bytes[8]! & 63) | 128
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return hex.replace(/^(........)(....)(....)(....)(............)$/, '$1-$2-$3-$4-$5')
}
function closeComparison() {
  comparisonDialog.value?.close()
  comparisonDraft.value = undefined
  followupOptions.value = []
}
async function openComparison(message?: Message, question = '', ids: number[] = [], skill: ReportSkill = 'compare-reports', followupId?: number) {
  if (comparisonBusy.value || sending.value || uploading.value || !props.canRead) return
  const current = version
  await refreshModelStatus()
  if (current !== version || !props.canRead) return
  if (!modelDestination.value) {
    error.value = '当前未配置 AI 解读服务。'
    return
  }
  const task = message?.comparison_task
  skill = task?.skill_name || skill
  if (skill === 'prepare-followup') {
    try {
      const care = await props.request(`/members/${props.memberId}/care`) as { followups: FollowupOption[] }
      if (current !== version || !props.canRead) return
      followupOptions.value = care.followups.filter(row => ['pending', 'postponed'].includes(row.state))
    } catch (cause) {
      if (current === version) error.value = (cause as Error).message
      return
    }
  }
  const isResume = !!task && task.state !== 'done' && task.destination === modelDestination.value && (
    skill === 'compare-reports' || task.state === 'interrupted' ||
    (task.state === 'failed' && (!task.followup_id || followupOptions.value.some(row => row.id === task.followup_id))))
  if (!isResume && !agentFeatures.value[skill]) {
    error.value = '此类新任务已暂停，可查看历史任务或使用档案整理。'
    return
  }
  const previousQuestion = message && messages.value.slice(0, messages.value.indexOf(message)).reverse()
    .find(row => row.role === 'user')?.content
  comparisonDraft.value = { requestId: comparisonRequestId(), messageId: isResume ? message?.id : undefined,
    question: question || previousQuestion || input.value.trim() ||
      (skill === 'prepare-followup' ? '根据已登记安排和报告整理复查准备清单' : '比较两份体检报告的指标变化'),
    ids: (task?.report_ids || ids).filter(id => comparisonReports.value.some(report => report.id === id)).slice(0, 2),
    destination: modelDestination.value, skill,
    followupId: followupOptions.value.find(row => row.id === (followupId || task?.followup_id))?.id ?? null }
  await nextTick()
  if (current === version) comparisonDialog.value?.showModal()
}
async function submitComparison() {
  const draft = comparisonDraft.value
  if (!draft || comparisonBusy.value || !props.canRead || !draft.question.trim() ||
      (draft.messageId && draft.skill === 'compare-reports' && draft.ids.length !== 2)) return
  const current = version
  const member = props.memberId
  comparisonBusy.value = true
  error.value = ''
  comparisonDialog.value?.close()
  try {
    const chat = await ensureChat()
    if (current !== version || !props.canRead || member !== props.memberId) return
    const path = `/members/${member}/assistant/report-comparison`
    const selection = { destination: draft.destination, report_ids: draft.ids }
    await props.request(draft.messageId ? `${path}/${draft.messageId}/resume` : path, {
      method: 'POST',
      body: JSON.stringify(draft.messageId ? selection : { ...selection, request_id: draft.requestId,
        question: draft.question.trim(), conversation_id: chat,
        ...(draft.skill === 'prepare-followup' ? { skill: draft.skill, followup_id: draft.followupId } : {}) }),
    })
    if (current === version) {
      closeComparison()
      if (input.value.trim() === draft.question.trim()) input.value = ''
      await loadHistory()
    }
  } catch (cause) {
    if (current === version) {
      const message = (cause as Error).message
      await loadHistory()
      if (member === props.memberId && activeChat.value) error.value = message
    }
  } finally { comparisonBusy.value = false }
}
watch(() => [props.memberId, props.canRead], closeComparison)
const investigationDrafts = ref<Record<number, string>>({})
const continuingInvestigation = ref<number>()
let investigationController: AbortController | undefined

async function continueInvestigation(message: Message, answer?: string) {
  const task = message.investigation_task
  const chat = activeChat.value
  if (!task || !chat || continuingInvestigation.value || sending.value || !props.canRead) return
  const member = props.memberId
  const current = version
  const controller = new AbortController()
  investigationController = controller
  continuingInvestigation.value = message.id
  error.value = ''
  try {
    const response = await props.requestResponse(`/members/${member}/assistant/report-investigation/${message.id}/resume`, {
      method: 'POST', headers: { Accept: chatStreamType }, signal: controller.signal,
      body: JSON.stringify({ conversation_id: chat, destination: task.destination, answer }),
    })
    await readChatReply<Message>(response, () => {}, () => {}, () => {})
    if (version === current && member === props.memberId && chat === activeChat.value) {
      delete investigationDrafts.value[message.id]
      await loadHistory()
    }
  } catch (cause) {
    if (version === current && !controller.signal.aborted) {
      const detail = (cause as Error).message
      await loadHistory()
      if (member === props.memberId && chat === activeChat.value) error.value = detail
    }
  } finally {
    if (investigationController === controller) {
      investigationController = undefined
      continuingInvestigation.value = undefined
    }
  }
}
watch(() => [props.memberId, props.canRead, activeChat.value], () => {
  investigationController?.abort()
  investigationController = undefined
  continuingInvestigation.value = undefined
  investigationDrafts.value = {}
})
const modelDestination = ref('')
const agentFeatures = ref<Record<ReportSkill, boolean>>({ 'compare-reports': true, 'prepare-followup': true })
const modelLabel = ref('AI')
type ReplyMode = 'ai' | 'local'
function storedReplyMode(): ReplyMode {
  try { return sessionStorage.getItem('jiahe-chat-reply-mode') === 'local' ? 'local' : 'ai' }
  catch { return 'ai' }
}
const replyPreference = ref<ReplyMode>(storedReplyMode())
const replyMode = computed<ReplyMode>(() => modelDestination.value ? replyPreference.value : 'local')
function chooseReplyMode(mode: ReplyMode) {
  replyPreference.value = mode
  try { sessionStorage.setItem('jiahe-chat-reply-mode', mode) } catch { /* Mode still applies in this chat. */ }
}
const includeHistory = ref(false)
const includeHealthContext = ref(false)
type AnalysisChoice = { destination?: string; includeHistory?: boolean; includeHealthContext?: boolean }
const pendingAnalysis = ref<{ ids: number[]; destination: string; question: string } | null>(null)
const canIncludeReportBackground = computed(() => {
  const ids = pendingAnalysis.value?.ids || []
  return ids.length > 0 && ids.every(id => {
    const report = props.reports.find(item => item.id === id)
    return report?.subject_status === 'confirmed'
  })
})
const canIncludeHealthContext = computed(() => canIncludeReportBackground.value || !!pendingAnalysis.value
  && !pendingAnalysis.value.ids.length && !looksLikePastedReport(pendingAnalysis.value.question))
let resolveAnalysis: ((choice: AnalysisChoice | null) => void) | undefined
const preparingAnalysis = ref(false)
// This only bypasses the consent dialog for a clear local request. The server enforces the restriction.
function hasLocalInstruction(question: string) {
  const direct = /^(?:小康[：:\s]*)?(?:(?:这|本)(?:次|轮|条|次请求|段对话|个会话)|当前(?:会话|对话)|以后|今后|始终)?(?:也|请|务必|一律)*\s*(?:(?:仅|只)(?:在|用)?(?:本地|本机)(?:查询|查看|处理|读取|分析|(?:档案|资料)(?:处理|回答)?)|(?:不要|别|不必|禁止|请勿|不允许)[^“”「」]{0,36}?(?:外发|联网|(?:发送|发|传输|传|提交|上传|提供)(?:给|到|至)?\s*(?:(?:外部|云端|第三方)\s*(?:模型|AI|服务)|模型|AI)))$/i
  return question.split(/[。！？!?；;，,\n]+/).some(part => direct.test(part.trim()))
}
function finishAnalysis(choice: AnalysisChoice | null) {
  const resolve = resolveAnalysis
  resolveAnalysis = undefined
  pendingAnalysis.value = null
  consentDialog.value?.close()
  resolve?.(choice)
}
async function requestReportAnalysis(question: string, ids: number[], requireModel = false) {
  if (!question.trim() || sending.value || uploading.value || memorySaving.value || historyLoading.value || props.loading
      || preparingAnalysis.value || resolveAnalysis || !props.canRead) return false
  if (hasLocalInstruction(question)) return send(question, ids)
  const member = props.memberId
  const chat = activeChat.value
  preparingAnalysis.value = true
  await refreshModelStatus()
  preparingAnalysis.value = false
  if (member !== props.memberId || chat !== activeChat.value || !props.canRead || !consentDialog.value) return false
  if (requireModel && !modelDestination.value) {
    error.value = '当前无法确认 AI 服务，请重试或切换到本地档案。'
    return false
  }
  let choice: AnalysisChoice | null = {}
  if (modelDestination.value) {
    includeHistory.value = false
    includeHealthContext.value = false
    choice = await new Promise<AnalysisChoice | null>(resolve => {
      resolveAnalysis = resolve
      pendingAnalysis.value = { ids: [...ids], destination: modelDestination.value, question }
      void nextTick(() => {
        if (resolveAnalysis === resolve) consentDialog.value?.showModal()
      })
    })
  }
  if (!choice || member !== props.memberId || chat !== activeChat.value || !props.canRead) return false
  return await send(question, ids, choice)
}
function submitPrompt(question = input.value) {
  const text = question.trim()
  if (!text || initialModelStatusLoading.value || preparingAnalysis.value) return
  const selected = text === input.value.trim() ? retryReports.value : []
  if (hasLocalInstruction(text)) return send(text, selected)
  if (looksLikePastedReport(text)) {
    return replyMode.value === 'local' ? send(text, []) : requestReportAnalysis(text, [], true)
  }
  if (replyMode.value === 'local') return send(text, selected)
  const shortAnalysis = /^(?:请|能不能|可以|麻烦)?(?:帮我|给我|帮忙)?(?:再|继续|接着)?(?:(?:分析|解读|解释|解一下|看一看|看看|看)(?:一下|下)?(?:这份|这张|这个|这次)?(?:吧|吗)?|(?:这份|这张|这个|这次|上面这份)(?:呢|报告呢)|有什么(?:问题|异常)|(?:严重|正常)吗)$/.test(text.replace(/[\s，。！？、；,.!?]+/g, ''))
  const reportReference = /(?:这|那)(?:份|张)(?:报告|单)|刚上传|(?:上一|前一|第[一二三四五六七八九十\d]+)项|这(?:项|次|个结果|些指标|和.{0,16}有(?:什么)?关系)|刚才的(?:数值|指标|结果)/.test(text)
  const linked = shortAnalysis || reportReference ? focusedReportIds() : []
  const ids = selected.length ? selected : linked
  const eligible = ids.every(id => props.reports.some(report => report.id === id && report.ocr_status === 'done'))
  if (mentionsOcrError(text)) return send(text, eligible ? ids : [])
  if (!eligible) return send(text, [])
  const reportQuestion = /报告|化验单|检查单|检验单|体检|化验结果/.test(text) && /分析|解读|看|异常|严重|解一下|意思|比较|对比/.test(text)
  const count = reportQuestion ? requestedCount(text) : null
  const clinicalMemoryQuestion = /风险|影响|原因|一起(?:用|吃)|相互作用|怎么(?:用|吃|治|预防)|是否需要|怎么理解|说明什么/.test(text)
  const memoryTask = /^(?:小康[，,、：:\s]*)?(?:请)?(?:帮我记住|记住|帮我记一下)/.test(text)
    || (!clinicalMemoryQuestion && !text.includes('用药计划') && /记住了什么|记得什么|健康记忆|对话记忆|我的过敏|我对什么过敏|我有哪些过敏|我的用药|我的家族病史/.test(text))
  if (memoryTask || (count && Math.min(count, 6) !== ids.length) || ((reportQuestion || shortAnalysis) && !ids.length)) {
    return send(text, [])
  }
  return requestReportAnalysis(text, ids, true)
}

function looksLikePastedReport(text: string) {
  return text.length >= 55 && /报告|检验单|检查单|化验单|体检结果/.test(text)
    && new Set(text.match(/参考(?:区间|范围|值)?|结果|项目|单位/g)).size >= 2
}

function composerKey(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return
  event.preventDefault()
  void submitComposer()
}
const showTools = ref(false)
const conversation = ref<HTMLElement>()
let conversationObserver: ResizeObserver | undefined
let followingLatest = true
let lastScrollTop = 0
function trackScroll() {
  const el = conversation.value
  if (!el) return
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= 12
  if (el.scrollTop < lastScrollTop && !nearBottom) followingLatest = false
  else if (nearBottom) followingLatest = true
  lastScrollTop = el.scrollTop
}
function fallbackCopy(text: string) {
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  textarea.style.pointerEvents = 'none'
  document.body.append(textarea)
  textarea.select()
  const copied = document.execCommand('copy')
  textarea.remove()
  if (!copied) throw new Error('Clipboard copy failed')
}
async function copyAssistantMessage(message: Message) {
  if (message.role !== 'assistant' || !message.content.trim()) return
  const sources = citations(message)
  const text = message.content.replace(/\[((?:KB|REPORT|FACT)-\d+)\]/g, (_, id: string) =>
    sources[id] ? `〔${sources[id].title}〕` : '')
  try {
    if (navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(text) }
      catch { fallbackCopy(text) }
    } else fallbackCopy(text)
    copyState.value = { messageId: message.id, status: 'copied' }
  } catch {
    copyState.value = { messageId: message.id, status: 'failed' }
  }
  clearTimeout(copyStateTimer)
  copyStateTimer = setTimeout(() => { copyState.value = null }, 2200)
}
const previewDialog = ref<HTMLDialogElement>()
const imagePreview = ref<{ attachment: Attachment; time: string } | null>(null)
const memoryDrafts = ref<Record<number, string>>({})
const memoryCategories = ref<Record<number, string>>({})
const memorySaving = ref(false)
function isSavedUserText(message: Message) {
  return props.canRead && props.canWrite && message.role === 'user'
    && message.id > 0 && message.content.trim().length >= 4 && !message.uploading
    && !['out_of_scope', 'health_uncertainty', 'plan_unavailable', 'local_privacy'].includes(message.mode || '')
    && !message.attachments?.length && !message.report_ids?.length && !message.report_id
}
function canExtractMessage(message: Message) {
  return props.canManage && props.memberRelation === '本人' && !message.local_only
    && message.required_scope !== 'supervise' && isSavedUserText(message)
}
function memoryCategory(message: Message) {
  const content = memoryDrafts.value[message.id] ?? message.memory_proposal?.content ?? ''
  return memoryCategories.value[message.id] ?? (isFamilyHistoryStatement(content) ? 'family_history' : 'other')
}
async function saveMemory(message: Message) {
  if (!props.canWrite || sending.value || memorySaving.value || !message.memory_proposal) return
  const current = version
  const content = (memoryDrafts.value[message.id] ?? message.memory_proposal.content).trim()
  if (!content) return
  memorySaving.value = true; error.value = ''
  try {
    await props.request(`/members/${props.memberId}/memories`, { method: 'POST', body: JSON.stringify({ content, category: memoryCategory(message), source_message_id: message.id, confirmed: true }) })
    if (current === version) await loadHistory()
  } catch (e) { if (current === version) error.value = (e as Error).message }
  finally { memorySaving.value = false }
}
const clockFormat = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
const fullTimeFormat = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' })
const dayFormat = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' })
const displayMessages = computed(() => {
  let previousDay = ''
  const today = dayFormat.format(new Date())
  const yesterday = dayFormat.format(new Date(Date.now() - 86400000))
  return messages.value.map(message => {
    const date = message.created_at ? new Date(message.created_at) : null
    const failure = reportFailure(message)
    if (!date || Number.isNaN(date.getTime())) return { ...message, failure, dayLabel: '', clock: '', fullTime: '' }
    const day = dayFormat.format(date)
    const dayLabel = day !== previousDay ? (day === today ? '今天' : day === yesterday ? '昨天' : day.replaceAll('-', '/')) : ''
    previousDay = day
    return { ...message, failure, dayLabel, clock: clockFormat.format(date), fullTime: fullTimeFormat.format(date) }
  })
})
async function openImage(attachment: Attachment, time: string) {
  imagePreview.value = { attachment, time }
  await nextTick()
  previewDialog.value?.showModal()
}
let version = 0
let memberVersion = 0
function storageKey() { return `xiaokang-active-chat-${props.memberId}` }
function reportTaskStorageKey(chatId: number) { return `xiaokang-report-task-${props.memberId}-${chatId}` }
watch([reportTask, reportChoices, reportPicker], () => {
  if (!activeChat.value || !props.canRead) return
  try {
    const key = reportTaskStorageKey(activeChat.value)
    if (reportTask.value) sessionStorage.setItem(key, JSON.stringify({ task: reportTask.value, choices: reportChoices.value, open: reportPicker.value }))
    else sessionStorage.removeItem(key)
  } catch { /* The active task still works when browser storage is unavailable. */ }
}, { deep: true })
async function refreshChats() {
  const memberId = props.memberId
  const rows = await props.request(`/members/${memberId}/assistant/conversations`)
  if (memberId === props.memberId) chats.value = rows
}
async function initializeChats() {
  const current = ++memberVersion
  ++version
  discardActiveReply()
  interruptedSend.value = undefined
  activeChat.value = null
  messages.value = []
  memoryDrafts.value = {}; memoryCategories.value = {}
  chats.value = []
  input.value = ''
  clearPendingFiles()
  resetReportTask()
  uploadedIds.value = []
  uploadSummary.value = ''
  historyOpen.value = false
  error.value = ''
  if (!props.memberId || !props.canRead) return
  historyLoading.value = true
  try {
    await refreshChats()
    if (current !== memberVersion) return
    if (props.sourceTarget) {
      const target = props.sourceTarget
      if (chats.value.some(chat => chat.id === target.conversationId)) {
        await selectChat(target.conversationId)
        if (messages.value.some(message => message.id === target.messageId)) {
          await scrollToReply(target.messageId)
        } else error.value = '这条原对话当前不可查看。'
      } else error.value = '这条原对话当前不可查看。'
      if (current === memberVersion) emit('sourceOpened')
      return
    }
    if (localStorage.getItem(storageKey()) === 'new') return
    const saved = Number(localStorage.getItem(storageKey()))
    const chat = chats.value.find(chat => chat.id === saved) || chats.value[0]
    if (chat) await selectChat(chat.id)
  } catch (e) { if (current === memberVersion) error.value = (e as Error).message }
  finally { if (current === memberVersion) historyLoading.value = false }
}
async function selectChat(id: number) {
  let savedTask: string | null = null
  try { savedTask = sessionStorage.getItem(reportTaskStorageKey(id)) } catch { /* Optional session state. */ }
  activeChat.value = id
  localStorage.setItem(storageKey(), String(id))
  historyOpen.value = false
  editingChat.value = null
  input.value = ''
  clearPendingFiles()
  resetReportTask()
  uploadedIds.value = []
  uploadSummary.value = ''
  showTools.value = false
  await loadHistory()
  if (savedTask && activeChat.value === id && props.canRead) {
    try {
      const saved = JSON.parse(savedTask)
      if (messages.value.some(message => message.id === saved.task?.messageId && message.mode === 'report_selection')) {
        reportTask.value = saved.task
        reportChoices.value = Array.isArray(saved.choices) ? saved.choices.filter((value: unknown) => typeof value === 'number').slice(0, 6) : []
        reportPicker.value = !!saved.open
      }
    } catch { /* An invalid saved draft can be selected again from the message. */ }
  }
}
async function newChat() {
  if (sending.value || uploading.value || historyLoading.value) return
  ++version
  activeChat.value = null
  localStorage.setItem(storageKey(), 'new')
  messages.value = []
  interruptedSend.value = undefined
  input.value = ''
  clearPendingFiles()
  resetReportTask()
  error.value = ''
  uploadedIds.value = []
  uploadSummary.value = ''
  historyOpen.value = false
  showTools.value = false
  conversation.value?.scrollTo({ top: 0 })
}
async function ensureChat(signal?: AbortSignal) {
  if (activeChat.value) return activeChat.value
  const memberId = props.memberId
  const row: Chat = await props.request(`/members/${memberId}/assistant/conversations`, { method: 'POST', body: JSON.stringify({}), signal })
  if (memberId !== props.memberId) throw new Error('成员已切换，请重新发送')
  chats.value.unshift(row)
  activeChat.value = row.id
  localStorage.setItem(storageKey(), String(row.id))
  return row.id
}
async function renameChat(chat: Chat) {
  const title = editTitle.value.trim()
  if (!title) return
  try {
    const row: Chat = await props.request(`/members/${props.memberId}/assistant/conversations/${chat.id}`, { method: 'PATCH', body: JSON.stringify({ title }) })
    chat.title = row.title
    editingChat.value = null
  } catch (e) { error.value = (e as Error).message }
}
const questions = ['帮我解读体检报告', '最近的健康指标怎么样？', '今天的计划完成了吗？']

function removePendingFile(index: number) {
  const [removed] = pendingFiles.value.splice(index, 1)
  if (removed) URL.revokeObjectURL(removed.url)
  pendingUpload = undefined
}
function clearPendingFiles() {
  for (const { url } of pendingFiles.value) URL.revokeObjectURL(url)
  pendingFiles.value = []
  pendingUpload = undefined
}
function chooseAttachments(event: Event) {
  const target = event.target as HTMLInputElement
  const files = Array.from(target.files || [])
  target.value = ''
  if (!files.length || !props.canWrite || sending.value || uploading.value) return
  const task = reportPicker.value ? reportTask.value : null
  const slots = Math.max(0, task ? (selectionTarget.value || 6) - reportChoices.value.length : 6)
  if (pendingFiles.value.length + files.length > slots) {
    error.value = `这次最多还能添加 ${Math.max(0, slots - pendingFiles.value.length)} 份报告。`
    return
  }
  if (files.some(file => file.size > 10 * 1024 * 1024)) {
    error.value = '每份报告须在 10 MB 以内，请重新选择。'
    return
  }
  pendingFiles.value.push(...files.map(file => ({ file, url: URL.createObjectURL(file) })))
  pendingUpload = undefined
  showTools.value = false
  error.value = ''
}

function submitComposer() {
  return pendingFiles.value.length ? sendAttachments() : submitPrompt()
}

async function sendAttachments() {
  if (sending.value || uploading.value || props.loading || historyLoading.value || !props.canWrite || !props.canRead) return
  const files = [...pendingFiles.value]
  const text = input.value.trim()
  const task = reportPicker.value ? reportTask.value : null
  if (task && reportChoices.value.length + files.length > (selectionTarget.value || 6)) {
    error.value = '待选报告已超过本次所需数量，请减少附件。'
    return
  }
  const member = props.memberId
  const current = version
  uploading.value = true
  uploadSummary.value = ''
  showTools.value = false
  error.value = ''
  if (!pendingUpload || pendingUpload.text !== text) {
    const token = Array.from(crypto.getRandomValues(new Uint8Array(18)), byte => byte.toString(16).padStart(2, '0')).join('')
    pendingUpload = { token, text }
  }
  const optimistic: Message = {
    id: -Date.now(), role: 'user', mode: 'report_upload', content: text, uploading: true, created_at: new Date().toISOString(),
    attachments: files.map(({ file, url }) => ({ report_id: 0, name: file.name, mime: file.type, url })),
  }
  messages.value.push(optimistic)
  await scrollToBottom()
  try {
    const chatId = await ensureChat()
    if (version !== current || member !== props.memberId) return
    const form = new FormData()
    for (const { file } of files) form.append('file', file)
    form.append('content', text)
    form.append('upload_token', pendingUpload.token)
    const result: { reports: (MedicalReport & { duplicate: boolean })[] } = await props.request(
      `/members/${member}/reports?source=chat&batch=true&conversation_id=${chatId}${task ? '&analysis=deferred' : ''}`,
      { method: 'POST', body: form },
    )
    if (version !== current) return
    const identifiers = result.reports.map(report => report.id)
    uploadedIds.value = [...new Set(identifiers)]
    if (task && reportTask.value === task) reportChoices.value = [...new Set([...reportChoices.value, ...identifiers])]
    const saved = result.reports.filter(report => !report.duplicate).length
    const reused = result.reports.length - saved
    uploadSummary.value = [saved ? `${saved} 份新报告已归档` : '', reused ? `${reused} 份已存在，已关联原件` : ''].filter(Boolean).join('；')
    input.value = ''
    clearPendingFiles()
    await loadHistory()
    emit('uploaded')
    void refreshChats().catch(() => { /* The upload is already saved. */ })
  } catch (e) {
    if (version === current) {
      messages.value = messages.value.filter(message => message.id !== optimistic.id)
      error.value = (e as Error).message
    }
  } finally {
    uploading.value = false
  }
}

async function loadHistory() {
  const current = ++version
  messages.value = []
  interruptedSend.value = undefined
  error.value = ''
  if (!props.memberId || !props.canRead || !activeChat.value) return
  historyLoading.value = true
  try {
    const rows = await props.request(`/members/${props.memberId}/assistant/messages?conversation_id=${activeChat.value}`)
    if (version === current) {
      messages.value = rows
    }
  } catch (e) {
    if (version === current) error.value = (e as Error).message
  } finally {
    if (version === current) {
      // Render the messages before measuring: while loading, only the placeholder exists.
      historyLoading.value = false
      const latest = messages.value.at(-1)
      if (latest?.role === 'assistant' && reportFailure(latest)) await scrollToReply(latest.id)
      else if (messages.value.length) await scrollToBottom()
      else { await nextTick(); conversation.value?.scrollTo({ top: 0 }) }
    }
  }
}
async function scrollToBottom(force = true) {
  if (force) followingLatest = true
  await nextTick()
  const el = conversation.value
  if (followingLatest && el) {
    el.scrollTo({ top: el.scrollHeight })
    lastScrollTop = el.scrollTop
  }
}
async function scrollToReply(messageId: number) {
  await nextTick()
  const reply = conversation.value?.querySelector(`[data-message-id="${messageId}"]`)
  if (reply) {
    followingLatest = false
    reply.scrollIntoView({ block: 'start' })
  }
}
async function send(text: string, reportIds: number[], choice: AnalysisChoice = {}) {
  const content = text.trim()
  if (!content || sending.value || uploading.value || memorySaving.value || historyLoading.value || props.loading || !props.canRead) return
  if (reportTask.value && content !== reportTask.value.question) closeReportPicker()
  const current = version
  const member = props.memberId
  const reply: ActiveReply = {
    controller: new AbortController(), stopRequested: false, timedOut: false,
    reveal: createReplyReveal(text => {
      if (activeReply !== reply) return
      draftReply.value = text
      void scrollToBottom(false)
    }),
  }
  activeReply = reply
  const isCurrent = () => activeReply === reply && version === current && member === props.memberId && props.canRead
  function watchNetwork() {
    clearTimeout(reply.timeout)
    reply.timeout = window.setTimeout(() => {
      reply.timedOut = true
      reply.controller.abort()
    }, 35000)
  }
  sending.value = true
  sendingReport.value = reportIds.length > 0
  sendingWithAI.value = !!choice.destination
  retryReports.value = []
  error.value = ''
  input.value = ''
  const prior = interruptedSend.value
  const sameRequest = prior?.content === content && prior.reportIds.join(',') === reportIds.join(',')
    && prior.choice?.destination === choice.destination && prior.choice?.includeHistory === choice.includeHistory
    && prior.choice?.includeHealthContext === choice.includeHealthContext
  const investigationRequestId = choice.destination && reportIds.length
    ? (sameRequest ? prior?.investigationRequestId : undefined) || comparisonRequestId() : undefined
  if (prior?.content === content) messages.value = messages.value.filter(message => message.id !== prior.userId && message.id !== prior.replyId)
  interruptedSend.value = undefined
  const optimistic: Message = { id: -Date.now(), role: 'user', content, created_at: new Date().toISOString() }
  messages.value.push(optimistic)
  await scrollToBottom()
  try {
    if (!isCurrent()) return false
    watchNetwork()
    const chatId = await ensureChat(reply.controller.signal)
    if (!isCurrent()) return false
    const response = await props.requestResponse(`/members/${member}/assistant/messages`, {
      headers: { Accept: chatStreamType }, signal: reply.controller.signal,
      method: 'POST', body: JSON.stringify({ content, report_ids: reportIds, conversation_id: chatId,
        model_destination: choice.destination, include_report_history: choice.includeHistory, include_health_context: choice.includeHealthContext,
        investigation_request_id: investigationRequestId }),
    })
    const saved = await readChatReply<Message>(response, text => {
      if (isCurrent() && !reply.controller.signal.aborted) reply.reveal.append(text)
    }, watchNetwork, stage => {
      if (isCurrent()) {
        reportStage.value = stage
        void scrollToBottom(false)
      }
    })
    clearTimeout(reply.timeout)
    if (!isCurrent()) return false
    const answer = saved.find(message => message.role === 'assistant')
    if (answer?.content && !reportFailure(answer)) {
      revealingSavedReply.value = true
      const animation = reply.reveal.finish(answer.content)
      if (reply.stopRequested) reply.reveal.showAll()
      await animation
    }
    if (!isCurrent()) return false
    messages.value = messages.value.filter(m => m.id !== optimistic.id).concat(saved)
    draftReply.value = ''
    const savedQuestion = saved.find(message => message.role === 'user')
    if (answer?.mode === 'plan_create' && savedQuestion && props.canWrite && props.canSupervise) {
      emit('startPlan', content, !!savedQuestion.local_only, savedQuestion.id)
      return true
    }
    const selection = saved.find(message => message.mode === 'report_selection')
    if (selection) openReportPicker(selection)
    if (followingLatest && selection && answer) {
      await scrollToReply(answer.id)
    }
    void refreshChats().catch(() => { /* The reply is already saved. */ })
    return true
  } catch (e) {
    if (isCurrent()) {
      const incomplete = reply.stopRequested ? '已停止生成。' : reply.timedOut ? '连接超时，回答未完成。'
        : e instanceof TypeError ? '连接中断，回答未完成。' : (e as Error).message || '回答未完成。'
      const replyId = optimistic.id - 1
      messages.value.push({ id: replyId, role: 'assistant', content: draftReply.value, incomplete,
        mode: choice.destination && draftReply.value ? 'model' : undefined, created_at: new Date().toISOString() })
      interruptedSend.value = { userId: optimistic.id, replyId, content, reportIds: [...reportIds], useAI: !!choice.destination,
        investigationRequestId, choice }
      input.value = content
      retryReports.value = [...reportIds]
    }
    return false
  } finally {
    if (activeReply === reply) {
      discardActiveReply()
      await scrollToBottom(false)
    }
  }
}
watch(() => [props.memberId, props.canRead], initializeChats)
watch(() => [props.memberId, props.canRead, activeChat.value], () => {
  if (resolveAnalysis) finishAnalysis(null)
})
watch(() => props.memberId, () => { uploadedIds.value = []; previewDialog.value?.close(); imagePreview.value = null })
watch(() => props.reports.map(report => report.id + ':' + report.ocr_status + ':' + report.revision).join(','), async () => {
  // Keep failed/missing selections visible so the user can retry or replace them.
  const ids = new Set(messages.value.flatMap(message => [
    ...(message.report_ids || []), ...(message.attachments?.map(attachment => attachment.report_id) || []),
  ]))
  if (messages.value.some(message => analysisPending(message) || message.auto_analysis === 'blocked')) void refreshAutomaticAnalysis(true)
  else if (!sending.value && !uploading.value && !interruptedSend.value &&
    (ids.size || messages.value.some(message => !!message.report_sources?.length))) await loadHistory()
})

let analysisPoll: ReturnType<typeof setInterval> | undefined
let refreshingAnalysis = false
let analysisUpdates = 0
const updatingAnalysis = ref<number>()
async function refreshAutomaticAnalysis(includeBlocked = false) {
  if (refreshingAnalysis || updatingAnalysis.value || uploading.value || historyLoading.value || !activeChat.value || !props.canRead) return
  const jobs = new Set(messages.value.filter(message => analysisPending(message) || message.comparison_task?.state === 'running' || message.investigation_task?.state === 'running'
    || (includeBlocked && message.auto_analysis === 'blocked')).map(message => message.id))
  if (!jobs.size) return
  const current = version
  const updateVersion = analysisUpdates
  refreshingAnalysis = true
  try {
    const query = new URLSearchParams({ conversation_id: String(activeChat.value) })
    for (const id of [...jobs].slice(0, 64)) query.append('message_ids', String(id))
    const rows: Message[] = await props.request(`/members/${props.memberId}/assistant/messages?${query}`)
    if (current !== version || updateVersion !== analysisUpdates) return
    const updates = new Map(rows.filter(row => jobs.has(row.id)).map(row => [row.id, row]))
    messages.value = messages.value.map(message => updates.get(message.id) || message)
    await scrollToBottom(false)
  } catch { /* Retry on the next poll. */ }
  finally { refreshingAnalysis = false }
}
async function changeAutomaticAnalysis(message: Message, action: 'stop' | 'retry') {
  if (updatingAnalysis.value) return
  const current = version
  analysisUpdates++
  updatingAnalysis.value = message.id
  try {
    const updated: Message = await props.request(`/members/${props.memberId}/assistant/automatic-analysis/${message.id}`, {
      method: 'POST', body: JSON.stringify({ action }),
    })
    if (version === current) messages.value = messages.value.map(row => row.id === updated.id ? updated : row)
  } catch (e) {
    if (version === current) {
      error.value = (e as Error).message
      if (action === 'retry' && (e as { code?: string }).code === 'model_destination_changed') retryReportAnalysis(message, true)
    }
  } finally { updatingAnalysis.value = undefined }
}
async function refreshModelStatus() {
  try {
    const status = await props.request('/assistant/status')
    agentFeatures.value = { 'compare-reports': status.agent_features?.['compare-reports'] !== false,
      'prepare-followup': status.agent_features?.['prepare-followup'] !== false }
    modelDestination.value = status.configured ? (status.memory_destination || '') : ''
    modelLabel.value = /^deepseek/i.test(status.model || '') ? 'DeepSeek' : 'AI'
    modelStatus.value = modelDestination.value ? '' : 'AI 服务未配置，当前使用本地档案'
  } catch {
    modelDestination.value = ''
    modelStatus.value = '暂时无法读取模型连接状态'
  }
}
onMounted(async () => {
  analysisPoll = setInterval(refreshAutomaticAnalysis, 1000)
  conversationObserver = new ResizeObserver(() => {
    if (followingLatest) conversation.value?.scrollTo({ top: conversation.value.scrollHeight })
  })
  if (conversation.value) conversationObserver.observe(conversation.value)
  await refreshModelStatus()
  initialModelStatusLoading.value = false
  await initializeChats()
  if (props.requestedReport) {
    const identifier = props.requestedReport
    await newChat()
    emit('analyzed')
    await requestReportAnalysis('请解读这份报告的主要发现。', [identifier])
  }
})
onUnmounted(() => { ++version; ++memberVersion; clearInterval(analysisPoll); clearPendingFiles(); discardActiveReply(); finishAnalysis(null); conversationObserver?.disconnect(); clearTimeout(copyStateTimer) })
</script>

<template>
  <section class="xiaokang-screen" :inert="historyOpen">
    <AgentInbox :member-id="memberId" :can-read="canRead" :can-supervise="canSupervise"
      :can-prepare="!!modelDestination && agentFeatures['prepare-followup']" :request="request"
      @prepare="id => openComparison(undefined, '', [], 'prepare-followup', id)" @followups="emit('openFollowups')"
      @week="(week, id) => emit('openWeeklyReview', week, id)" @report="id => emit('openReport', id)" />
    <header class="assistant-header">
      <button ref="historyTrigger" class="icon-btn" aria-label="打开对话列表" @click="historyOpen = true"><Menu :size="25" /></button>
      <h1 :title="activeTitle">小康<small class="active-chat-title">{{ activeTitle }}</small></h1>
      <button class="icon-btn" aria-label="新建对话" :disabled="sending || uploading || historyLoading" @click="newChat"><SquarePen :size="22" /></button>
      <button class="member-switch member-avatar-trigger" aria-label="切换当前成员" :disabled="sending || uploading || loading" @click="emit('members')"><MemberAvatar :member-id="memberId" :relation="memberRelation" /><span>{{ memberName || '选择成员' }}</span><ChevronDown :size="14" /></button>
    </header>
    <Teleport to="body"><div v-if="historyOpen" class="chat-history-backdrop" @click.self="historyOpen = false" @keydown.esc="historyOpen = false" tabindex="-1">
      <aside ref="historyPanel" class="chat-history-panel" role="dialog" aria-modal="true" aria-label="对话列表">
        <header><b>小康</b><button class="icon-btn" aria-label="关闭对话列表" autofocus @click="historyOpen = false"><X :size="22" /></button></header>
        <button class="history-new" :disabled="sending || uploading || historyLoading || !canRead" @click="newChat"><SquarePen :size="20" />新建对话</button>
        <label class="history-search"><Search :size="17" /><input v-model="search" aria-label="搜索对话" placeholder="搜索对话"></label>
        <p class="history-member">{{ memberName }}的对话</p>
        <div class="history-list">
          <p v-if="historyLoading" class="empty">正在加载…</p>
          <p v-else-if="!visibleChats.length" class="empty">{{ search ? '没有找到相关对话' : '开始第一段对话吧' }}</p>
          <section v-for="group in groupedChats" :key="group.label"><h2>{{ group.label }}</h2>
            <div v-for="chat in group.chats" :key="chat.id" class="history-row" :class="{ active: chat.id === activeChat }">
              <form v-if="editingChat === chat.id" @submit.prevent="renameChat(chat)"><input v-model="editTitle" aria-label="对话名称" maxlength="100" @keydown.esc.stop="editingChat = null"><button class="icon-btn" aria-label="保存对话名称"><Check :size="17" /></button><button class="icon-btn" type="button" aria-label="取消重命名" @click="editingChat = null"><X :size="17" /></button></form>
              <template v-else><button class="history-select" :disabled="sending || uploading" @click="selectChat(chat.id)"><MessageCircle :size="16" /><span>{{ chat.title }}</span></button><button class="icon-btn history-rename" :aria-label="'重命名 ' + chat.title" @click="editingChat = chat.id; editTitle = chat.title"><Pencil :size="15" /></button></template>
            </div>
          </section>
        </div>
        <footer><span>{{ memberName }}</span><small>每段对话独立保存</small></footer>
      </aside>
    </div></Teleport>
    <div ref="conversation" class="conversation" @scroll.passive="trackScroll">
      <p v-if="historyLoading" class="empty">正在加载对话…</p>
      <template v-else-if="!messages.length">
        <div class="assistant-intro">
          <span class="xiaokang-avatar"><HeartPulse :size="33" :stroke-width="1.8" /><i></i></span>
          <p class="hello">你好，我是小康</p>
          <h2>今天，想了解<br>什么健康近况？</h2>
          <p class="intro-description">一起看看{{ memberName || '家人' }}的健康近况吧。<br>记录、变化和日常计划，都可以问我。</p>
        </div>
        <div class="assistant-shortcuts">
          <button :disabled="uploading" @click="canWrite ? uploadInput?.click() : emit('navigate', '病历夹')"><span class="shortcut-icon peach"><FileHeart :size="23" /></span><b>上传报告</b><small>识别日期并归档</small></button>
          <button @click="emit('navigate', '慢病跟踪')"><span class="shortcut-icon violet"><Activity :size="23" /></span><b>健康趋势</b><small>关注每次变化</small></button>
          <button @click="emit('navigate', '生活计划')"><span class="shortcut-icon mint"><CalendarCheck :size="23" /></span><b>今日计划</b><small>打卡与执行情况</small></button>
        </div>
        <div class="suggested-questions"><p>你可以这样问小康</p><button v-for="question in questions" :key="question" :disabled="initialModelStatusLoading || preparingAnalysis || sending || loading || !canRead" @click="submitPrompt(question)">{{ question }}<Plus :size="16" /></button></div>
      </template>
      <div v-else class="chat-messages" aria-live="polite" @load.capture="scrollToBottom(false)">
        <p class="conversation-context">正在聊 · {{ memberName }}的健康档案</p>
        <template v-for="message in displayMessages" :key="message.id">
        <div v-if="message.dayLabel" class="chat-date-divider"><span>{{ message.dayLabel }}</span></div>
        <article class="chat-message" :class="message.role" :data-message-id="message.id">
          <div v-if="message.role === 'assistant'" class="message-author"><span class="mini-avatar"><HeartPulse :size="17" /></span>小康</div>
          <div v-if="message.attachments?.length" class="chat-attachments">
            <template v-for="attachment in message.attachments" :key="attachment.url">
              <button v-if="attachment.mime.startsWith('image/')" class="chat-photo" :aria-label="'查看上传图片 ' + attachment.name" @click="openImage(attachment, message.fullTime)"><img :src="attachment.url" :alt="attachment.name" loading="lazy"><span v-if="message.uploading" class="photo-uploading">正在上传…</span></button>
              <a v-else class="chat-document" :href="attachment.url" target="_blank" rel="noopener"><FileText :size="28" /><span><b>{{ attachment.name }}</b><small>{{ message.uploading ? '正在上传…' : 'PDF · 查看原件' }}</small></span></a>
            </template>
          </div>
          <div v-if="message.failure" class="chat-bubble chat-report-failure">
            <MarkdownMessage v-if="message.failure.comparison" :content="message.failure.comparison" :citations="citations(message)" @citation="showCitation(message.id, $event)" />
            <strong>报告解读未完成</strong>
            <p v-if="message.failure.reason">{{ message.failure.reason }}</p>
            <small v-if="message.failure.trace">查询编号 {{ message.failure.trace }}</small>
            <div v-if="messageReportIds(message).length" class="report-failure-action">
              <p>已保留所选报告，可直接重试。</p>
              <button type="button" class="secondary" :disabled="sending || uploading || loading || !canRead" @click="retryReportAnalysis(message)">重试解读</button>
            </div>
            <details v-if="message.failure.details">
              <summary>查看本地报告整理</summary>
              <MarkdownMessage :content="message.failure.details" :citations="citations(message)" @citation="showCitation(message.id, $event)" />
            </details>
          </div>
          <div v-else-if="message.incomplete || message.auto_analysis ? !!message.content : !message.attachments?.length || (message.content && (isReportUpload(message) || !message.content.startsWith('上传报告「')))" class="chat-bubble"><MarkdownMessage v-if="message.role === 'assistant'" :content="message.content" :citations="citations(message)" @citation="showCitation(message.id, $event)" /><template v-else>{{ message.content }}</template></div>
          <div v-if="message.auto_analysis" class="chat-interrupted" role="status">
            <span>{{ message.auto_analysis_note }}</span>
            <button v-if="analysisPending(message)" type="button" class="secondary" :disabled="!!updatingAnalysis" @click="changeAutomaticAnalysis(message, 'stop')">停止解读</button>
            <button v-else-if="message.auto_analysis === 'stopped' || message.auto_analysis === 'failed'" type="button" class="secondary" :disabled="!!updatingAnalysis" @click="changeAutomaticAnalysis(message, 'retry')">重试解读</button>
          </div>
          <details v-if="message.analysis_attempts?.length" class="chat-interrupted">
            <summary>解读过程</summary>
            <ol>
              <li v-for="attempt in message.analysis_attempts" :key="attempt.id">
                <time :datetime="attempt.started_at">{{ new Date(attempt.started_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) }}</time>
                · 开始解读<span v-if="attempt.generating_at"> → 生成结果</span><span v-if="attempt.checking_at"> → 核对依据</span> · {{ attemptResult(attempt) }}
              </li>
            </ol>
          </details>
          <div v-if="message.analysis_stale && messageReportIds(message).length" class="chat-interrupted" role="status">
            <span>这条历史解读的报告依据已更新。</span>
            <button v-for="id in message.changed_report_ids" :key="id" type="button" class="secondary" @click="emit('openReport', id)">核对报告 #{{ id }}</button>
            <button type="button" class="secondary" :disabled="sending || uploading || comparisonBusy || loading || !canRead"
              @click="message.comparison_task ? openComparison(message) : retryReportAnalysis(message, true)">使用最新报告解读</button>
          </div>
          <div v-if="message.investigation_task" class="chat-interrupted">
            <template v-if="message.investigation_task.state === 'waiting_answer' && message.investigation_task.question">
              <label :for="'investigation-answer-' + message.id">{{ message.investigation_task.question }}</label>
              <input :id="'investigation-answer-' + message.id" v-model="investigationDrafts[message.id]" maxlength="800"
                :disabled="!!continuingInvestigation || sending || !canRead" placeholder="补充本次解读所需信息">
              <button type="button" class="secondary" :disabled="!!continuingInvestigation || sending || !canRead || !investigationDrafts[message.id]?.trim()"
                @click="continueInvestigation(message, investigationDrafts[message.id]?.trim())">提交并继续分析</button>
              <button type="button" class="secondary" :disabled="!!continuingInvestigation || sending || !canRead"
                @click="continueInvestigation(message)">按现有资料解读</button>
            </template>
            <button v-else-if="['failed', 'interrupted'].includes(message.investigation_task.state)" type="button" class="secondary"
              :disabled="!!continuingInvestigation || sending || !canRead" @click="continueInvestigation(message)">继续深入解读</button>
            <span v-if="continuingInvestigation === message.id" role="status">正在用当前资料重新分析…</span>
            <details v-if="message.investigation_task.trace.some(attempt => attempt.steps.length)">
              <summary>取证过程</summary>
              <ol>
                <li v-for="(attempt, i) in message.investigation_task.trace" :key="i">
                  {{ attempt.state === 'waiting_answer' ? '等待补充' : attempt.state === 'done' ? '已完成' : '未完成' }}
                  <ul v-if="attempt.steps.length">
                    <li v-for="(step, j) in attempt.steps" :key="j">{{ comparisonToolNames[step.tool] }}{{ step.ok ? (step.count == null ? '' : ' · ' + step.count + ' 条') : ' · 未取得结果' }}</li>
                  </ul>
                </li>
              </ol>
            </details>
          </div>
          <div v-if="message.comparison_task" class="chat-interrupted">
            <button v-if="['waiting_reports', 'failed', 'interrupted'].includes(message.comparison_task.state)"
              type="button" class="secondary" :disabled="comparisonBusy" @click="openComparison(message)">{{ message.comparison_task.skill_name === 'prepare-followup' ? '重试准备' : '选择报告并继续' }}</button>
            <button v-if="message.comparison_task.followup_id" type="button" class="secondary" @click="emit('openFollowups')">查看复查安排</button>
            <template v-if="message.comparison_task.followup_stale">
              <span>这份清单所用的复查安排已更新。</span>
              <button type="button" class="secondary" :disabled="comparisonBusy" @click="openComparison(message)">重新准备</button>
            </template>
            <details v-if="message.comparison_task.trace.length">
              <summary>{{ message.comparison_task.skill_name === 'prepare-followup' ? '复查准备过程' : '报告比较过程' }} · {{ message.comparison_task.skill_version }}</summary>
              <ol>
                <li v-for="(attempt, i) in message.comparison_task.trace" :key="i">
                  {{ attempt.state === 'waiting_reports' ? '等待报告' : attempt.state === 'done' ? '已完成' : '未完成' }}
                  <span v-if="attempt.fallback"> · 本地整理</span>
                  <span v-if="attempt.context?.omitted_turns"> · 已压缩早期工具上下文</span>
                  <ul v-if="attempt.steps.length">
                    <li v-for="(step, j) in attempt.steps" :key="j">{{ comparisonToolNames[step.tool] }}{{ step.ok ? '' : ' · 未执行' }}</li>
                  </ul>
                </li>
              </ol>
            </details>
          </div>
          <button v-if="message.mode === 'report_upload' && message.content && message.attachments?.length && message.attachments.length === message.report_ids?.length && message.attachments.every(attachment => reports.some(report => report.id === attachment.report_id && report.ocr_status === 'done'))"
            type="button" class="secondary chat-upload-question" :disabled="sending || uploading || loading || !canRead" @click="requestReportAnalysis(message.content, messageReportIds(message))">让小康回答</button>
          <div v-if="message.incomplete" class="chat-interrupted">
            <span>{{ message.incomplete }}</span>
            <button v-if="interruptedSend?.replyId === message.id" class="secondary" type="button"
              :disabled="sending || uploading || loading || !canRead" @click="retryInterruptedSend">重试</button>
          </div>
          <ReportAnalysisDetails v-if="message.report_details && !message.analysis_stale" :details="message.report_details" @citation="showCitation(message.id, $event)" />
          <details v-if="message.fact_sources?.length" class="chat-report-source">
            <summary>引用的健康档案</summary>
            <ul class="source-indicators">
              <li v-for="source in message.fact_sources" :id="citationTarget(message.id, source.id)" :key="source.id" tabindex="-1">
                {{ source.subject }} · {{ source.name }} · {{ factSourceLabels[source.source_kind] || '档案填报' }}
                <span v-if="source.occurred_on"> · 事件时间 {{ source.occurred_on }}</span>
                <span v-if="source.recorded_at"> · 登记 {{ source.recorded_at.slice(0, 10) }}</span>
                <span v-if="source.clinical_review !== 'verified'"> · 未经临床核验</span>
                <button v-if="source.id.startsWith('FACT-')" type="button" class="text-link"
                  @click="emit('openFact', Number(source.id.slice(5)))">查看档案记录</button>
              </li>
            </ul>
          </details>
          <details v-if="message.measurement_sources?.length" class="chat-report-source">
            <summary>回答中可核对的历史读数</summary>
            <ul class="source-indicators">
              <li v-for="source in message.measurement_sources" :key="source.record_id">
                {{ source.date }} · {{ source.name }} {{ source.value }} {{ source.unit }} · {{ source.condition }} · {{ source.evidence_type }}
                <button v-if="source.report_id" type="button" class="text-link" @click="emit('openReport', source.report_id)">查看报告</button>
              </li>
            </ul>
          </details>
          <details v-if="message.knowledge_sources?.length || message.knowledge_notice" class="chat-report-source">
            <summary>{{ message.knowledge_sources?.length ? '医学文献' : '证据说明' }}</summary>
            <ol v-if="message.knowledge_sources?.length" class="source-indicators knowledge-references">
              <li v-for="(source, index) in message.knowledge_sources" :id="citationTarget(message.id, source.id)" :key="source.id" tabindex="-1">
                <div class="knowledge-reference-title">
                  <span>文献 {{ index + 1 }}</span>
                  <a :href="source.source_url || source.url" target="_blank" rel="noopener noreferrer">{{ source.document || source.title }}</a>
                </div>
                <small>{{ [publicationYear(source), source.publisher].filter(Boolean).join(' · ') }}</small>
                <small>{{ source.chapter_path || source.section }}</small>
                <small v-if="source.printed_page || source.physical_page || source.page">
                  {{ [source.printed_page && `印刷第 ${source.printed_page} 页`, source.physical_page && `PDF 第 ${source.physical_page} 页`, !source.physical_page && !source.printed_page && source.page && `第 ${source.page} 页`].filter(Boolean).join(' · ') }}
                </small>
                <small v-if="source.excerpt || source.summary" class="knowledge-quote-label">{{ source.excerpt_kind === 'summary' ? '知识摘要' : source.excerpt_kind === 'original' ? '原文片段' : '引用片段' }}</small>
                <blockquote v-if="source.excerpt || source.summary" class="source-quote">{{ source.excerpt || source.summary }}</blockquote>
                <template v-if="source.local_pdf_url">
                  <a class="source-pdf-link" :href="source.local_pdf_url" target="_blank" rel="noopener">打开 PDF 对应页</a>
                  <button type="button" class="text-link source-pdf-link" :aria-expanded="knowledgePagePreview === citationTarget(message.id, source.id)" @click="previewKnowledgePage(message.id, source.id)">{{ knowledgePagePreview === citationTarget(message.id, source.id) ? '收起页图' : '预览原文页图' }}</button>
                  <img v-if="knowledgePagePreview === citationTarget(message.id, source.id)" class="source-pdf-preview" :src="knowledgePreviewUrl(source)" :alt="'PDF 物理页 ' + source.physical_page">
                </template>
              </li>
            </ol>
            <small v-if="message.knowledge_notice" class="knowledge-mode-note">{{ message.knowledge_notice }}</small>
          </details>
          <div v-if="message.mode === 'report_selection' && !(reportPicker && reportTask?.messageId === message.id)" class="report-task-actions">
            <button class="secondary" :disabled="sending || uploading || loading || !canRead" @click="openReportPicker(message)">选择已有报告</button>
            <button v-if="canWrite" class="secondary" :disabled="sending || uploading || loading || !canRead" @click="uploadForReportTask(message)">上传报告</button>
          </div>
          <button v-if="message.role === 'assistant' && message.mode === 'archive' && !message.failure && messageReportIds(message).some(id => reports.some(report => report.id === id && report.ocr_status === 'done'))"
            type="button" class="secondary" :disabled="sending || uploading || loading || !canRead" @click="retryReportAnalysis(message)">{{ modelDestination ? '让小康解读' : '整理报告' }}</button>
          <button v-if="message.role === 'assistant' && message.mode === 'archive' && messageReportIds(message).length === 1 && reports.some(report => report.id === messageReportIds(message)[0])"
            class="text-link" type="button" :disabled="sending || uploading || loading" @click="emit('openReport', messageReportIds(message)[0]!)">打开报告</button>
          <form v-if="reportPicker && reportTask?.messageId === message.id" class="chat-report-picker" :aria-label="pickingForReview ? '选择待核对报告' : '选择分析报告'" @submit.prevent="submitReportChoice">
            <header><strong>{{ pickingForReview ? '选择待核对的报告' : `选择要分析的${selectionTarget ? ` ${selectionTarget} 份` : ''}报告` }}</strong><button type="button" class="icon-btn" aria-label="收起报告选择" @click="closeReportPicker"><X :size="18" /></button></header>
            <p class="report-picker-member">当前健康档案：<b>{{ memberName }}</b><button type="button" class="text-link" :disabled="sending || uploading" @click="emit('members')">切换成员</button></p>
            <p v-if="!pickingForReview" class="report-picker-hint">同次检查一起解读，不同日期比较变化。</p>
            <p v-if="reportTask.count && reportTask.count > 6" class="report-picker-hint">每次最多分析 6 份，请分批选择。</p>
            <fieldset v-if="pickerReports.length || unavailableChoices.length" class="report-choice-list"><legend class="sr-only">{{ memberName }}的报告</legend>
              <label v-for="id in unavailableChoices" :key="`missing-${id}`" class="report-choice selected"><input v-model="reportChoices" type="checkbox" :value="id"><span><b>报告 #{{ id }} 暂不可用</b><small>可取消选择后重新添加报告</small></span></label>
              <label v-for="report in pickerReports" :key="report.id" class="report-choice" :class="{ selected: reportChoices.includes(report.id) }">
                <input v-model="reportChoices" type="checkbox" :value="report.id" :disabled="sending || uploading || (!reportChoices.includes(report.id) && (report.ocr_status !== 'done' || reportChoices.length >= (selectionTarget || 6)))">
                <span><b>{{ report.test_name ? reportTitle(report) : report.name }}</b><small>{{ report.report_date || '日期待确认' }} · {{ memberName }}<span v-if="report.ocr_status !== 'done'"> · {{ report.ocr_status === 'failed' ? '识别失败' : '正在识别' }}</span></small></span>
              </label>
            </fieldset>
            <p v-else class="report-picker-hint">{{ memberName }}的档案还没有报告{{ canWrite ? '，可以直接上传。' : '，请联系有维护权限的家人上传。' }}</p>
            <p class="report-selection-count" role="status">已选 {{ reportChoices.length }}{{ selectionTarget ? ` / ${selectionTarget}` : '' }} 份<span v-if="selectionWaiting"> · 正在识别</span><span v-else-if="selectionFailed"> · 识别失败，请取消该份或前往病历夹重试</span><span v-else-if="selectionTarget && reportChoices.length < selectionTarget"> · 请再选择 {{ selectionTarget - reportChoices.length }} 份</span></p>
            <div class="actions">
              <button v-if="canWrite" type="button" class="secondary" :disabled="uploading || sending || reportChoices.length >= (selectionTarget || 6)" @click="uploadForReportTask()"><Plus :size="16" />上传报告</button>
              <button v-if="selectionFailed" type="button" class="secondary" @click="emit('navigate', '病历夹')">查看识别进度</button>
              <button type="submit" class="primary" :disabled="!canAnalyzeSelection || sending || uploading || loading || !canRead">{{ selectionWaiting ? '等待识别完成' : pickingForReview ? '核对所选报告' : (selectionTarget || reportChoices.length ? `分析这 ${selectionTarget || reportChoices.length} 份报告` : '分析所选报告') }}</button>
              <button v-if="modelDestination && agentFeatures['compare-reports'] && selectionTarget === 2 && !pickingForReview" type="button" class="secondary"
                :disabled="comparisonBusy || sending || uploading || loading || !canRead"
                @click="openComparison(undefined, reportTask?.question, reportChoices)">启动报告比较任务</button>
            </div>
          </form>
          <div v-if="message.role === 'user' && !isReportUpload(message) && (message.report_ids?.length || 0) > 1" class="message-selected-reports"><span v-for="report in reports.filter(report => message.report_ids?.includes(report.id))" :key="report.id"><FileText :size="14" />{{ reportLabel(report) }}</span></div>
          <div v-if="message.role === 'assistant' && (message.auto_analysis === 'blocked' || ['report_review', 'report_pending'].includes(message.mode || '')) && messageReportIds(message).length" class="report-task-actions">
            <button v-for="report in reports.filter(report => messageReportIds(message).includes(report.id))" :key="report.id" type="button" class="secondary" @click="emit('openReport', report.id)">
              <FileText :size="15" />{{ report.ocr_status === 'failed' && message.auto_analysis === 'blocked' ? (canWrite ? '查看原因并重试' : '查看识别状态') : message.mode === 'report_pending' && report.ocr_status !== 'done' && report.ocr_status !== 'failed' ? '查看识别进度' : message.mode !== 'report_review' ? '打开报告' : canWrite ? '核对报告' : '查看报告原件' }}{{ messageReportIds(message).length > 1 ? ` · ${reportLabel(report)}` : '' }}
            </button>
          </div>
          <template v-else-if="!message.auto_analysis" v-for="sourceReportId in sourceReportIds(message)" :key="sourceReportId">
          <details v-if="message.role === 'assistant' && reports.some(report => report.id === sourceReportId)" :id="reportCitationTarget(message, sourceReportId)" class="chat-report-source" tabindex="-1" @toggle="loadReportSource($event, sourceReportId)">
            <summary>个人健康数据 · {{ reportLabel(reports.find(report => report.id === sourceReportId)!) }}</summary>
            <p v-if="sourceLoading[sourceReportId]" class="source-note">正在加载报告明细…</p>
            <p v-if="sourceErrors[sourceReportId]" class="source-note" role="status">{{ sourceErrors[sourceReportId] }}</p>
            <template v-for="report in reports.filter(report => report.id === sourceReportId).map(report => sourceReports[report.id] || report)" :key="report.id">
              <a :href="`/api/v1/members/${memberId}/reports/${report.id}/file`" target="_blank" rel="noopener noreferrer">查看报告原件</a>
              <p v-if="report.indicators?.length" class="source-note">以下指标来自报告识别。</p>
              <ul v-if="report.indicators?.length" class="source-indicators">
                <li v-for="(item, index) in report.indicators" :key="index">
                  <strong>{{ item.name }}</strong>
                  <span>{{ item.value }} {{ item.unit }} · {{ item.flag }}</span>
                  <small>报告参考范围 {{ item.reference || '未识别' }}</small>
                </li>
              </ul>
              <p v-else class="source-note">指标明细请查看报告原件。</p>
            </template>
          </details>
          </template>
          <div v-if="message.memory_proposal" class="chat-memory-proposal">
            <h3>手动保存到{{ memberName }}的健康记忆</h3>
            <template v-if="message.memory_proposal.saved">
              <p>{{ message.memory_proposal.state === 'deleted' ? '这条记忆已移入回收站，可在健康记忆页面恢复。' : '已手动保存，可在健康记忆查看或编辑。' }}</p>
              <button class="text-link" @click="emit('navigate', '健康记忆')">管理健康记忆</button>
            </template>
            <template v-else-if="!message.memory_proposal.too_long && canWrite">
              <label>核对内容
                <textarea :value="memoryDrafts[message.id] ?? message.memory_proposal.content" maxlength="500" rows="3"
                  @input="memoryDrafts[message.id] = ($event.target as HTMLTextAreaElement).value"></textarea>
              </label>
              <label>分类
                <select :value="memoryCategory(message)" @change="memoryCategories[message.id] = ($event.target as HTMLSelectElement).value">
                  <option value="other">其他健康信息</option>
                  <option value="allergy">过敏与不耐受</option>
                  <option value="medication">用药情况</option>
                  <option value="history">既往情况</option>
                  <option value="family_history">家族病史</option>
                  <option value="preference">生活偏好</option>
                </select>
              </label>
              <small>请核对成员与内容。这条记忆默认仅在本地使用。</small>
              <button class="secondary" :disabled="memorySaving || !(memoryDrafts[message.id] ?? message.memory_proposal.content).trim()" @click="saveMemory(message)">
                <Check :size="15" />{{ memorySaving ? '保存中…' : '确认保存这条记忆' }}
              </button>
              <button class="text-link" @click="emit('navigate', '健康记忆')">前往 Gemini 提取</button>
            </template>
            <p v-else>{{ message.memory_proposal.too_long ? '信息过长，请缩短后重新发送。' : '需要健康记录维护权限才能保存。' }}</p>
          </div>
          <button v-if="message.role === 'assistant' && !message.comparison_task && message.report_sources?.length && !isReportUpload(message) && message.content.trim() && modelDestination && agentFeatures['compare-reports'] && canRead"
            class="text-link" type="button" :disabled="comparisonBusy || sending || uploading"
            @click="openComparison(undefined, '比较报告中的指标变化', message.report_sources.map(source => source.report_id))">选报告比较变化</button>
          <div v-if="isSavedUserText(message) && message.mode !== 'out_of_scope' && (canManage || canSupervise)" class="chat-fact-actions">
            <button v-if="canExtractMessage(message)" type="button" class="text-link chat-extract-fact"
              :disabled="sending" @click="emit('openMemoryExtraction', message.id)">提取健康事实</button>
            <button v-else-if="message.local_only || memberRelation !== '本人'" type="button" class="text-link"
              :disabled="sending" @click="emit('navigate', '健康档案')">前往档案手动登记</button>
            <button v-if="canSupervise && !message.memory_proposal" type="button" class="text-link"
              :disabled="sending" @click="emit('startPlan', message.content, !!message.local_only, message.id)">用这条需求制定计划</button>
            <button v-if="message.mode === 'health_correction'" type="button" class="text-link"
              :disabled="sending" @click="emit('navigate', '健康档案')">查看并更正已有记录</button>
          </div>
          <div class="chat-message-meta"><small v-if="message.mode && !isReportUpload(message) && !message.auto_analysis && !['report_selection', 'report_pending'].includes(message.mode)" class="answer-mode">{{ answerModeLabel(message) }}</small><time v-if="message.clock" :datetime="message.created_at || undefined" :title="message.fullTime">{{ message.clock }}</time><button v-if="message.role === 'assistant' && message.content.trim()" type="button" class="message-copy-button" :aria-label="copyState?.messageId === message.id && copyState.status === 'copied' ? '已复制小康回复' : '复制小康回复'" :title="copyState?.messageId === message.id && copyState.status === 'copied' ? '已复制' : '复制'" @click="copyAssistantMessage(message)"><Check v-if="copyState?.messageId === message.id && copyState.status === 'copied'" :size="14" /><Copy v-else :size="14" />{{ copyState?.messageId === message.id ? (copyState.status === 'copied' ? '已复制' : '复制失败') : '复制' }}</button></div>
        </article>
        </template>
        <article v-if="sending && draftReply" class="chat-message assistant" aria-live="off">
          <div class="message-author"><span class="mini-avatar"><HeartPulse :size="17" /></span>小康</div>
          <div class="chat-bubble chat-live-reply"><MarkdownMessage :content="draftReply" /></div>
          <small v-if="reportStage && !revealingSavedReply" class="chat-stream-progress" role="status">
            {{ reportStage === 'checking_report' ? '正在核对后续段落' : '正在生成后续解读' }}
          </small>
        </article>
        <div v-else-if="sending" class="thinking" role="status"><span></span><span></span><span></span>{{ reportStage === 'checking_report' ? '小康正在核对报告依据' : sendingReport ? '小康正在解读报告' : sendingWithAI ? '小康正在思考' : '小康正在整理记录' }}</div>
      </div>
      <p v-if="!canRead && !loading" class="chat-access-note">当前账号可查看获授权的生活计划。开启档案问答需要成员资料查看权限。</p>
    </div>
    <div class="composer-area">
      <input ref="uploadInput" type="file" accept=".jpg,.jpeg,.png,.pdf" multiple hidden aria-label="小康报告文件上传" @change="chooseAttachments">
      <p v-if="uploading" class="folder-progress" role="status">正在上传报告，请稍候…</p>
      <button v-if="uploadedIds.length" class="chat-folder-receipt" @click="uploadedIds.length === 1 ? emit('openReport', uploadedIds[0]!) : emit('navigate', '病历夹')"><FileHeart :size="18" /><span>{{ uploadSummary || (uploadedIds.length + ' 份报告已放入病历夹') }}<small>查看报告原件与识别状态</small></span><ChevronDown :size="15" /></button>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div v-if="showTools" class="composer-tools"><button v-if="canWrite" :disabled="uploading" @click="uploadInput?.click()"><FileHeart :size="19" />上传报告</button><button @click="emit('navigate', '病历夹'); showTools = false"><FileHeart :size="19" />病历夹</button><button v-if="canWrite" @click="emit('record'); showTools = false"><Activity :size="19" />记指标</button><button @click="emit('navigate', '健康记忆'); showTools = false"><MessageCircle :size="19" />健康记忆</button><button class="icon-btn" aria-label="收起工具" @click="showTools = false"><X :size="17" /></button></div>
      <ul v-if="pendingFiles.length" class="chat-upload-drafts" aria-label="待发送附件">
        <li v-for="({ file, url }, index) in pendingFiles" :key="url">
          <img v-if="file.type.startsWith('image/')" :src="url" alt=""><FileText v-else :size="22" />
          <span :title="file.name">{{ file.name }}</span>
          <button type="button" :aria-label="'移除 ' + file.name" :disabled="uploading" @click="removePendingFile(index)"><X :size="16" /></button>
        </li>
      </ul>
      <form class="chat-composer" @submit.prevent="submitComposer">
        <button v-if="canWrite" type="button" class="chat-attach-button" aria-label="添加照片或报告" :disabled="sending || uploading || loading || !canRead" @click="uploadInput?.click()"><ImagePlus :size="21" /></button>
        <MessageCircle v-else :size="22" class="composer-symbol" />
        <textarea v-model="input" rows="1" aria-label="向小康提问" :placeholder="pendingFiles.length ? '想让小康看什么？' : '问问小康，关心的事…'" :maxlength="pendingFiles.length ? 2000 : 16000" :disabled="sending || uploading || loading || !canRead" autocomplete="off" @keydown="composerKey"></textarea>
        <button v-if="sending" class="stop-reply" type="button" @click="stopReply">
          <Square v-if="!revealingSavedReply" :size="14" aria-hidden="true" />{{ revealingSavedReply ? '显示全文' : '停止生成' }}
        </button>
        <button v-else-if="input.trim() || pendingFiles.length" class="send-message" type="submit" aria-label="发送消息" :aria-describedby="pendingFiles.length ? 'chat-attachment-upload-note' : undefined" :disabled="uploading || initialModelStatusLoading || preparingAnalysis || loading || memorySaving || historyLoading || !canRead"><ArrowUp :size="22" /></button>
        <button v-else class="composer-plus" type="button" aria-label="打开快捷操作" @click="showTools = !showTools"><Plus :size="25" /></button>
      </form>
      <div v-if="pendingFiles.length" class="chat-upload-options">
        <p id="chat-attachment-upload-note" class="assistant-mode">先归档原件。打开报告可人工核对，或单独确认发送给云端识别。</p>
      </div>
      <div v-else-if="modelDestination" class="chat-send-mode">
        <div class="chat-mode-picker" role="group" aria-label="小康回复方式">
          <button type="button" :aria-pressed="replyMode === 'ai'" :disabled="sending || preparingAnalysis" @click="chooseReplyMode('ai')">{{ modelLabel }}</button>
          <button type="button" :aria-pressed="replyMode === 'local'" :disabled="sending || preparingAnalysis" @click="chooseReplyMode('local')">本地档案</button>
        </div>
        <small>{{ replyMode === 'ai' ? '发送前确认' : '查看已保存档案' }}</small>
        <button v-if="replyMode === 'ai' && agentFeatures['compare-reports']" type="button" class="secondary" :disabled="comparisonBusy || sending || loading || !canRead" @click="openComparison()">比较两份报告</button>
        <button v-if="replyMode === 'ai' && agentFeatures['prepare-followup']" type="button" class="secondary" :disabled="comparisonBusy || sending || loading || !canRead"
          @click="openComparison(undefined, '', [], 'prepare-followup')">准备复查</button>
      </div>
      <p v-else class="assistant-mode">{{ modelStatus }}</p>
      <p v-if="comparisonBusy" class="assistant-mode" role="status">正在整理所选资料…</p>
    </div>
    <dialog ref="comparisonDialog" class="modal" :aria-label="comparisonDraft?.skill === 'prepare-followup' ? '复查准备任务' : '报告比较任务'" @cancel.prevent="closeComparison">
      <form v-if="comparisonDraft" @submit.prevent="submitComparison">
        <h2>{{ comparisonDraft.skill === 'prepare-followup' ? '准备复查' : comparisonDraft.messageId ? '继续比较报告' : '比较两份报告' }}</h2>
        <p style="overflow-wrap:anywhere">接收服务：{{ comparisonDraft.destination }}</p>
        <label v-if="!comparisonDraft.messageId">要整理的问题
          <input v-model="comparisonDraft.question" maxlength="1000" required>
        </label>
        <template v-if="comparisonDraft.skill === 'prepare-followup'">
          <p>本次使用所选报告和已选复查日期。资料不足时，准备清单会标出缺项。</p>
          <label>关联已登记复查
            <select v-model="comparisonDraft.followupId" :disabled="!!comparisonDraft.messageId">
              <option :value="null">暂不关联</option>
              <option v-for="row in followupOptions" :key="row.id" :value="row.id">{{ row.title }} · {{ row.due_date }}</option>
            </select>
          </label>
        </template>
        <p v-else>将发送本次问题和所选报告的结构化结果。报告不足时，可以先创建任务，之后补选。</p>
        <fieldset v-if="comparisonReports.length">
          <legend>选择已完成识别的报告</legend>
          <label v-for="report in comparisonReports" :key="report.id">
            <input v-model="comparisonDraft.ids" type="checkbox" :value="report.id"
              :disabled="comparisonDraft.ids.length === 2 && !comparisonDraft.ids.includes(report.id)">
            {{ report.test_name || report.name }} · {{ report.report_date || '日期待核对' }}
          </label>
        </fieldset>
        <p v-else>当前没有已完成识别的报告。</p>
        <div class="actions">
          <button type="button" class="secondary" @click="closeComparison">取消</button>
          <button type="submit" class="primary"
            :disabled="!comparisonDraft.question.trim() || (!!comparisonDraft.messageId && comparisonDraft.skill === 'compare-reports' && comparisonDraft.ids.length !== 2)">
            {{ comparisonDraft.messageId ? '确认发送并继续' : '确认发送并创建任务' }}
          </button>
        </div>
      </form>
    </dialog>
    <dialog ref="consentDialog" class="modal" aria-label="确认发送给 AI" @cancel.prevent="finishAnalysis(null)">
      <template v-if="pendingAnalysis">
        <h2>确认发送给 AI</h2>
        <p>成员：{{ memberName }}</p>
        <p style="overflow-wrap:anywhere">接收服务：{{ pendingAnalysis.destination }}</p>
        <p v-if="!looksLikePastedReport(pendingAnalysis.question)" class="chat-consent-question">{{ pendingAnalysis.question }}</p>
        <template v-if="pendingAnalysis.ids.length || looksLikePastedReport(pendingAnalysis.question)">
          <p>发送本次问题和报告的结构化结果。</p>
          <ul v-if="pendingAnalysis.ids.length"><li v-for="id in pendingAnalysis.ids" :key="id">{{ reports.find(report => report.id === id)?.name || ('报告 #' + id) }}</li></ul>
          <template v-if="canIncludeReportBackground">
          </template>
          <p v-else>核对原件的受检者后，可以结合这个成员的历史和健康档案。</p>
        </template>
        <p v-else>发送本次问题。追问时可能附带最近的相关问题。科普问题只使用公开医学资料。</p>
        <label v-if="canIncludeHealthContext"><input v-model="includeHistory" type="checkbox"> 同时发送与问题相关的历史指标</label>
        <label v-if="canIncludeHealthContext"><input v-model="includeHealthContext" type="checkbox"> 同时发送本次问题相关、已确认的健康档案（如病史、家族史或实际用药）</label>
        <div class="actions">
          <button type="button" class="secondary" autofocus @click="finishAnalysis(null)">取消</button>
          <button type="button" class="secondary" @click="finishAnalysis({})">仅在本地整理</button>
          <button type="button" class="primary" @click="finishAnalysis({ destination: pendingAnalysis.destination, includeHistory: canIncludeHealthContext && includeHistory, includeHealthContext: canIncludeHealthContext && includeHealthContext })">确认发送</button>
        </div>
      </template>
    </dialog>
    <dialog ref="previewDialog" class="chat-image-dialog" aria-label="上传图片原图预览" @close="imagePreview = null" @click="($event.target === previewDialog) && previewDialog?.close()">
      <template v-if="imagePreview">
        <button class="image-preview-close" aria-label="关闭图片预览" autofocus @click="previewDialog?.close()"><X :size="24" /></button>
        <img :src="imagePreview.attachment.url" :alt="imagePreview.attachment.name">
        <footer><span>{{ imagePreview.attachment.name }}</span><time v-if="imagePreview.time">{{ imagePreview.time }}</time><a :href="imagePreview.attachment.url" target="_blank" rel="noopener">打开原图 ↗</a></footer>
      </template>
    </dialog>
  </section>
</template>
