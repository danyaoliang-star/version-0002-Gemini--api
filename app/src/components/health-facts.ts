export type FactKind = 'medication' | 'allergy' | 'history' | 'family_history' | 'event' | 'habit'
export type RecordType = 'actual_use' | 'prescribed' | 'confirmed' | 'suspected' | 'none_known' | 'unknown'
  | 'reported_history' | 'suspected_history' | 'denied_history' | 'family_condition' | 'visit' | 'health_event' | 'habit' | 'preference' | 'barrier'
export type SourceKind = 'self_report' | 'caregiver_report' | 'reported_clinician_plan' | 'report_reference' | 'ai_candidate'
export type MedicationStatus = 'active' | 'paused' | 'stopped'
export type Severity = 'mild' | 'moderate' | 'severe' | 'unknown'
export type FamilyLinkTarget = { id: number; name: string }

export type FactData = {
  name?: string
  dose?: string
  unit?: string
  frequency?: string
  route?: string
  start_date?: string
  end_date?: string
  status?: MedicationStatus
  reaction?: string
  occurred_on?: string
  severity?: Severity
  detail?: string
  relationship?: string
  valid_until?: string
}

export type HealthFact = {
  id: number
  kind: FactKind
  record_type: RecordType
  data: FactData
  source: { kind: SourceKind; note?: string; report_id?: number; report_revision?: number; report_date?: string;
    origin?: 'ai_candidate' | 'family_history_link'; message_id?: number; conversation_id?: number; quote?: string; target_fact_id?: number;
    source_status?: string; informant_label?: string; subject_label?: string; clinical_review?: string }
  confirmation: 'pending' | 'confirmed' | 'inactive' | 'withdrawn'
  revision: number
  reason: string
  recorded_at: string
  updated_at?: string
  conflicting_ids?: number[]
  source_available?: boolean
  effective_state?: 'pending' | 'confirmed' | 'inactive' | 'withdrawn' | 'expired'
  subject_label?: string
  informant_label?: string
  clinical_review?: string
  family_link?: { status: 'available' | 'saved' | 'unavailable' | 'no_access' | 'needs_review'; target?: FamilyLinkTarget }
}

export const kindLabels = { medication: '用药记录', allergy: '过敏记录', history: '既往病史',
  family_history: '家族病史', event: '重要健康事件', habit: '生活习惯与偏好' }
export const addLabels = { medication: '用药', allergy: '过敏', history: '病史', family_history: '家族史', event: '健康事件', habit: '生活习惯' }
export const relationships = ['父亲', '母亲', '兄弟姐妹', '子女', '祖辈', '其他亲属', '关系未知']
export const recordLabels: Record<RecordType, string> = {
  actual_use: '实际用药',
  prescribed: '医嘱方案',
  confirmed: '已确认过敏',
  suspected: '疑似过敏',
  none_known: '自述无已知过敏',
  unknown: '过敏情况未知',
  reported_history: '报告的既往病史',
  suspected_history: '疑似情况',
  denied_history: '自述无此病史',
  family_condition: '亲属健康情况',
  visit: '就诊记录',
  health_event: '健康事件',
  habit: '生活习惯',
  preference: '行为偏好',
  barrier: '执行困难',
}
export const recordTypes: Record<FactKind, RecordType[]> = {
  medication: ['actual_use', 'prescribed'],
  allergy: ['confirmed', 'suspected', 'none_known', 'unknown'],
  history: ['reported_history', 'suspected_history', 'denied_history'],
  family_history: ['family_condition'],
  event: ['visit', 'health_event'],
  habit: ['habit', 'preference', 'barrier'],
}
export const sourceLabels: Record<SourceKind, string> = {
  self_report: '本人自述',
  caregiver_report: '家人或照护者自述',
  reported_clinician_plan: '转述医嘱',
  report_reference: '关联报告原件',
  ai_candidate: 'AI 候选',
}
export const statusLabels: Record<MedicationStatus, string> = { active: '当前', paused: '已暂停', stopped: '已停止' }
export const severityLabels: Record<Severity, string> = { mild: '轻', moderate: '中', severe: '重', unknown: '未知' }
export const confirmationLabels = { pending: '待确认', confirmed: '填报已确认', inactive: '已停用', withdrawn: '已撤销' }

export function factTitle(fact: HealthFact) {
  return fact.data.name || recordLabels[fact.record_type]
}
