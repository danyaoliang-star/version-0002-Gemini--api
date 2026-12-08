<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

type Settings = {
  owner: boolean
  self_profile?: boolean
  configured?: boolean
  active?: boolean
  granted?: boolean
  model?: string
  destination?: string
  revision?: number
}
type Message = { id: number; excerpt: string }
const props = defineProps<{ memberId: number; initialMessageId?: number; request: (path: string, options?: RequestInit) => Promise<any> }>()
const emit = defineEmits<{ extracted: [messageId: number] }>()
const settings = ref<Settings>()
const messages = ref<Message[]>([])
const selected = ref<number>()
const excerpt = ref('')
const allow = ref(false)
const agree = ref(false)
const busy = ref(false)
const updating = ref(false)
const feedback = ref('')
const error = ref('')
const controller = new AbortController()
const path = `/members/${props.memberId}/health-memory/extraction`
const original = computed(() => messages.value.find(row => row.id === selected.value))

function request(suffix = '', options?: RequestInit) {
  return props.request(path + suffix, { ...options, signal: controller.signal })
}
function clearSelection() {
  selected.value = undefined
  excerpt.value = ''
  agree.value = false
}
function failure(cause: unknown) {
  if (!controller.signal.aborted) error.value = (cause as Error).message
}
async function refresh() {
  try {
    settings.value = await request()
    if (!settings.value?.active) {
      messages.value = []
      clearSelection()
    }
  } catch (cause) {
    failure(cause)
    settings.value = undefined
    messages.value = []
    clearSelection()
  }
}
async function consent(enabled: boolean) {
  if (updating.value || !settings.value || (enabled && !allow.value)) return
  updating.value = true
  error.value = ''
  feedback.value = ''
  try {
    const { revision, destination, model } = settings.value
    settings.value = await request('', { method: 'PUT', body: JSON.stringify({ enabled, revision, destination, model }) })
    allow.value = false
    if (!enabled) {
      messages.value = []
      clearSelection()
    }
    feedback.value = enabled ? '已同意使用所选对话原句提取候选。' : '已撤回外传同意。'
    if (enabled && props.initialMessageId !== undefined) await loadMessages(props.initialMessageId)
  } catch (cause) {
    failure(cause)
    await refresh()
  } finally { updating.value = false }
}
async function loadMessages(messageId?: number) {
  error.value = ''
  clearSelection()
  try {
    const result = await request(messageId === undefined ? '/messages' : `/messages?message_id=${messageId}`)
    messages.value = result.messages
    if (messageId !== undefined && messages.value.some(message => message.id === messageId)) {
      selected.value = messageId
      selectMessage()
    }
    feedback.value = messages.value.length ? '' : messageId === undefined ? '没有可选的本人对话。' : '这条对话当前无法提取。'
  } catch (cause) { failure(cause) }
}
function selectMessage() {
  excerpt.value = original.value?.excerpt ?? ''
  agree.value = false
}
async function extract() {
  const source = original.value
  if (busy.value || !settings.value?.self_profile || !settings.value.active || !agree.value ||
      !source?.excerpt.includes(excerpt.value.trim())) return
  busy.value = true
  error.value = ''
  feedback.value = ''
  agree.value = false
  try {
    const result = await request('/candidates', { method: 'POST', body: JSON.stringify({
      message_id: source.id, excerpt: excerpt.value.trim(), consent_revision: settings.value.revision, confirmed_send: true,
    }) })
    feedback.value = result.needs_self_profile ? '请切换到唯一标记为「本人」的档案后再提取。其他成员可在授权范围内手动填报。'
      : result.created.length ? `已提取 ${result.created.length} 条待确认记录。`
      : result.duplicates ? '已有对应候选或档案。' : '这段原句中没有可用的候选。'
    emit('extracted', source.id)
  } catch (cause) {
    failure(cause)
    if ((cause as Error & { status?: number }).status === 409) await refresh()
  } finally { busy.value = false }
}

onMounted(async () => {
  await refresh()
  if (settings.value?.self_profile && settings.value.active && props.initialMessageId !== undefined) await loadMessages(props.initialMessageId)
})
onBeforeUnmount(() => controller.abort())
</script>

<template>
  <section v-if="settings?.owner || error" class="memory-card extraction-card" aria-label="从对话提取记忆">
    <header><h2>从对话提取记忆 · Gemini</h2></header>
    <template v-if="settings?.owner">
    <p v-if="!settings.self_profile">对话提取仅用于唯一标记为「本人」的档案。其他成员可在授权范围内手动填报。</p>
    <p v-else-if="!settings.configured">当前环境尚未配置 Gemini 记忆提取。可以继续在档案中手动记录与核对。</p>
    <template v-else>
      <p>提取时只向 Gemini 发送你选中的一段原句，结果进入待确认列表。已发送内容由服务商按其条款处理，撤回同意会阻止后续发送。</p>
      <p class="muted">{{ settings.model }} · {{ settings.destination }}</p>
    </template>
    <form v-if="settings.self_profile && settings.configured && !settings.active" @submit.prevent="consent(true)">
      <label class="memory-check"><input v-model="allow" type="checkbox" required>我同意向 Gemini 发送逐次选定的对话原句</label>
      <button class="secondary" :disabled="updating || !allow">保存外传同意</button>
    </form>
    <button v-if="settings.granted" class="secondary" type="button" :disabled="updating" @click="consent(false)">撤回外传同意</button>
    <form v-if="settings.self_profile && settings.active" @submit.prevent="extract">
      <button class="secondary" type="button" @click="loadMessages()">选择本人对话</button>
      <label v-if="messages.length">对话来源<select v-model="selected" @change="selectMessage">
        <option :value="undefined" disabled>请选择一条</option>
        <option v-for="message in messages" :key="message.id" :value="message.id">{{ message.excerpt.slice(0, 64) }}</option>
      </select></label>
      <template v-if="original">
        <label>将发送的原句<textarea v-model="excerpt" rows="3" maxlength="500" @input="agree = false"></textarea></label>
        <p class="muted">可以缩短到一句连续原文，请核对这段内容属于当前档案成员。</p>
        <label class="memory-check"><input v-model="agree" type="checkbox" required>本次发送这段原句</label>
        <button class="primary" :disabled="busy || !agree || !excerpt.trim() || !original.excerpt.includes(excerpt.trim())">{{ busy ? '正在提取…' : '提取待确认记忆' }}</button>
      </template>
    </form>
    </template>
    <button v-else class="secondary" type="button" @click="error = ''; refresh()">重新读取提取设置</button>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="feedback" role="status">{{ feedback }}</p>
  </section>
</template>

<style scoped>
.extraction-card { display:grid; gap:10px; }
.extraction-card h2,.extraction-card p { margin:0; overflow-wrap:anywhere; }
.extraction-card form { display:grid; gap:8px; }
.extraction-card button { width:fit-content; }
.extraction-card :is(select,textarea) { width:100%; box-sizing:border-box; }
</style>
