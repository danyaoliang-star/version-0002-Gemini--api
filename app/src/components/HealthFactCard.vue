<script setup lang="ts">
import { computed } from 'vue'
import { confirmationLabels, factTitle, recordLabels, severityLabels, sourceLabels, statusLabels, type HealthFact } from './health-facts'

const props = defineProps<{ fact: HealthFact; memberId: number; canWrite?: boolean; versionView?: boolean }>()
const emit = defineEmits<{
  edit: [fact: HealthFact]; history: [fact: HealthFact]; revoke: [fact: HealthFact];
  linkFamily: [fact: HealthFact]; familyState: [fact: HealthFact, active: boolean]
  openChat: [conversationId: number, messageId: number]
}>()
const dose = computed(() => [props.fact.data.dose, props.fact.data.unit].filter(Boolean).join(' '))
const linkedSource = computed(() => props.fact.source.origin === 'family_history_link')
const sourceText = computed(() => {
  const { kind, source } = props.fact
  if (linkedSource.value) return '家人转述'
  if (source.kind === 'ai_candidate') return '用户口述 · AI 候选'
  if (kind === 'family_history' && source.kind === 'self_report') return '用户口述'
  return sourceLabels[source.kind]
})
const subjectLabel = computed(() => props.fact.subject_label ?? props.fact.source.subject_label ?? props.fact.data.relationship)
const informantLabel = computed(() => props.fact.informant_label ?? props.fact.source.informant_label)
const review = computed(() => props.fact.clinical_review ?? props.fact.source.clinical_review)
const staleLink = computed(() => linkedSource.value && (props.fact.source_available === false
  || ['stale', 'unavailable', 'needs_review'].includes(props.fact.source.source_status ?? '')))
const familyTarget = computed(() => props.fact.family_link?.status === 'available' ? props.fact.family_link.target : undefined)
const recorded = computed(() => {
  const value = props.fact.recorded_at || props.fact.updated_at
  if (!value) return '未记录'
  const date = new Date(value)
  return !Number.isFinite(date.getTime()) ? '未记录' : date.toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short',
  })
})
</script>

<template>
  <article class="fact-card" :id="versionView ? undefined : 'health-fact-' + fact.id" :tabindex="versionView ? undefined : -1"
    :aria-label="versionView ? '版本 ' + fact.revision : factTitle(fact)">
    <header>
      <h4>{{ versionView ? '版本 ' + fact.revision + ' · ' : '' }}{{ factTitle(fact) }}</h4>
      <span v-if="fact.data.name" class="fact-tag">{{ recordLabels[fact.record_type] }}</span>
      <span v-if="fact.data.status" class="fact-tag">{{ statusLabels[fact.data.status] }}</span>
      <span class="fact-tag" :class="{ caution: fact.confirmation !== 'confirmed' }">{{ confirmationLabels[fact.confirmation] }}</span>
      <span v-if="fact.effective_state === 'expired'" class="fact-tag caution">已失效</span>
      <span v-if="staleLink" class="fact-tag caution">来源待核对</span>
    </header>
    <dl class="fact-data">
      <template v-if="fact.kind === 'medication'">
        <div v-if="dose"><dt>剂量</dt><dd>{{ dose }}</dd></div>
        <div v-if="fact.data.frequency"><dt>频率</dt><dd>{{ fact.data.frequency }}</dd></div>
        <div v-if="fact.data.route"><dt>用药途径</dt><dd>{{ fact.data.route }}</dd></div>
        <div v-if="fact.data.start_date"><dt>开始</dt><dd>{{ fact.data.start_date }}</dd></div>
        <div v-if="fact.data.end_date"><dt>停止</dt><dd>{{ fact.data.end_date }}</dd></div>
      </template>
      <template v-else>
        <div v-if="fact.data.reaction"><dt>反应</dt><dd>{{ fact.data.reaction }}</dd></div>
        <div v-if="fact.data.occurred_on || fact.kind === 'history' || fact.kind === 'family_history'"><dt>发生时间</dt><dd>{{ fact.data.occurred_on || '未提供' }}</dd></div>
        <div v-if="fact.data.severity"><dt>记录程度</dt><dd>{{ severityLabels[fact.data.severity] }}</dd></div>
        <div v-if="subjectLabel"><dt>信息主体</dt><dd>{{ subjectLabel }}</dd></div>
        <div v-if="informantLabel"><dt>提供者</dt><dd>{{ informantLabel }}</dd></div>
        <div v-if="review === 'unverified'"><dt>临床核验</dt><dd>未核验</dd></div>
        <div v-if="fact.data.valid_until"><dt>有效至</dt><dd>{{ fact.data.valid_until }}</dd></div>
        <div v-if="fact.data.detail && !linkedSource" class="fact-source"><dt>补充说明</dt><dd>{{ fact.data.detail }}</dd></div>
      </template>
      <div class="fact-source">
        <dt>来源</dt>
        <dd>
          {{ sourceText }}
          <span v-if="linkedSource"> · 关联自家族病史</span>
          <template v-if="fact.source.report_id && !linkedSource">
            <a v-if="fact.source_available !== false" :href="'/api/v1/members/' + memberId + '/reports/' + fact.source.report_id + '/file'" target="_blank" rel="noopener noreferrer">原件 #{{ fact.source.report_id }}</a>
            <span v-else>原件已变更或当前不可用</span>
            <span v-if="fact.source.report_revision"> · 来源版本 {{ fact.source.report_revision }}</span>
          </template>
          <span v-if="fact.source.note && !linkedSource" class="source-note">{{ fact.source.note }}</span>
          <template v-if="fact.source.message_id && !linkedSource">
            <details v-if="fact.source.quote">
              <summary>查看登记时保留的原句</summary>
              <span class="source-note">{{ fact.source.quote }}</span>
            </details>
            <button v-if="fact.source.conversation_id" type="button" class="text-link"
              @click="emit('openChat', fact.source.conversation_id, fact.source.message_id)">打开原对话</button>
          </template>
        </dd>
      </div>
      <div><dt>录入时间</dt><dd>{{ recorded }}</dd></div>
      <div v-if="versionView && fact.reason" class="fact-source"><dt>变更原因</dt><dd>{{ fact.reason }}</dd></div>
    </dl>
    <p v-if="fact.conflicting_ids?.length" class="conflict-note">与同成员的其他记录存在冲突。先核对发生时间和来源。</p>
    <p v-if="staleLink" class="conflict-note">关联来源已变更或不可核对。请核对这条个人病史。</p>
    <template v-if="!versionView && fact.confirmation === 'confirmed' && fact.family_link">
      <p v-if="fact.family_link.status === 'saved'" class="link-note">已另存到{{ fact.family_link.target?.name || '亲属' }}的个人病史。</p>
      <p v-else-if="fact.family_link.status === 'needs_review'" class="conflict-note">个人病史关联需要核对。当前家族病史已保留。</p>
      <p v-else-if="fact.family_link.status === 'unavailable' || fact.family_link.status === 'no_access'"
        class="link-note">已保存家族病史。匹配到唯一且可编辑的亲属档案后才可另存。</p>
    </template>
    <div v-if="!versionView" class="fact-actions">
      <button v-if="canWrite && !linkedSource && (fact.confirmation === 'confirmed' || fact.confirmation === 'pending')"
        type="button" class="secondary" @click="emit('edit', fact)">
        {{ fact.confirmation === 'pending' ? '核对记录' : '更正记录' }}
      </button>
      <button type="button" class="secondary" @click="emit('history', fact)">修改历史</button>
      <button v-if="canWrite && fact.confirmation === 'confirmed' && familyTarget && fact.source_available !== false"
        type="button" class="secondary" @click="emit('linkFamily', fact)">另存到{{ familyTarget.name }}的个人病史</button>
      <button v-if="canWrite && fact.kind === 'family_history' && (fact.confirmation === 'confirmed' || fact.confirmation === 'inactive')"
        type="button" class="secondary" @click="emit('familyState', fact, fact.confirmation === 'inactive')">
        {{ fact.confirmation === 'inactive' ? '恢复家族病史' : '停用家族病史' }}
      </button>
      <button v-if="canWrite && fact.confirmation !== 'withdrawn'" type="button" class="text-link revoke" @click="emit('revoke', fact)">
        {{ fact.confirmation === 'pending' && fact.source.kind === 'ai_candidate' ? '拒绝候选' : '撤销记录' }}
      </button>
    </div>
  </article>
</template>

<style scoped>
.fact-card { border:1px solid #e0e7f4; border-radius:12px; display:grid; gap:10px; padding:14px; min-width:0; }
.fact-card>header { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
h4 { margin:0 5px 0 0; font-size:15px; overflow-wrap:anywhere; }
.fact-tag { padding:3px 7px; border-radius:5px; line-height:1.4; color:#27416d; background:#edf2fc; font-size:12px; }
.fact-tag.caution { background:#fff3e3; color:#74451c; }
.fact-data { display:flex; flex-wrap:wrap; column-gap:19px; row-gap:7px; margin:0; font-size:13px; }
.fact-data>div { display:flex; gap:6px; align-items:baseline; min-width:0; }
.fact-data dt { color:#514c68; flex:none; }
.fact-data dd { margin:0; overflow-wrap:anywhere; }
.fact-data .fact-source { flex-basis:100%; }
.source-note { display:block; white-space:pre-wrap; }
.fact-source a { margin-left:6px; color:#2056bc; }
.fact-actions { display:flex; flex-wrap:wrap; gap:7px; align-items:center; }
.fact-actions button { min-height:38px; font-size:13px; padding:6px 11px; }
.fact-actions .revoke { color:#9b3c32; min-height:38px; }
.conflict-note { font-size:13px; margin:0; color:#714212; }
.link-note { font-size:13px; margin:0; color:#514c68; }
</style>
