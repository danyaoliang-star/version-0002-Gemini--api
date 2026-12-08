const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('Loopback fixture required')
const url = pathname => new URL(pathname, base).href
const out = process.env.FAMILY_HEALTH_UI_OUTPUT
const button = (page, name) => page.getByRole('button', { name, exact: typeof name === 'string' })
const dialog = page => page.locator('dialog[open]')
const nav = page => page.getByRole('navigation', { name: '主导航' })
const extract = page => page.getByRole('region', { name: '从对话提取记忆' })
const facts = page => page.getByRole('region', { name: '结构化健康档案' })
const card = (page, name) => page.getByRole('article', { name, exact: true })
const userMessage = (page, text) => page.locator('.chat-message.user').filter({ hasText: text }).last()
const history = '我曾有合成病史甲。'
const familyHistory = '我父亲患有合成家族病史乙。'
const multiple = history + familyHistory + '我正在服用合成药品丙。' + '我轮班时睡眠时间不固定。'

async function ok(response) {
  assert.equal(response.status(), 200, await response.text())
  return response.json()
}
async function photo(page, name) {
  if (!out) return
  await fs.mkdir(out, { recursive: true })
  await page.screenshot({ path: path.join(out, name) })
}
async function login(page, username) {
  await page.goto(base.href)
  await page.getByLabel('账号', { exact: true }).fill(username)
  await page.getByLabel('密码', { exact: true }).fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await page.getByLabel('验证码', { exact: true }).fill('ACD23')
  await button(page, '登录').click()
  await nav(page).waitFor()
}
async function choose(page, name) {
  await button(page, '切换当前成员').click()
  await button(page.getByRole('dialog', { name: '选择家庭成员' }), '切换到' + name).click()
}
async function chat(page) { await button(nav(page), '小康').click() }
async function archive(page) {
  await button(nav(page), '我的').click()
  await button(page, '健康档案').click()
  await facts(page).waitFor()
}
async function send(page, text, options = {}) {
  if (options.ai) await button(page, 'AI').click()
  else await button(page, '本地档案').click()
  await page.getByLabel('向小康提问').fill(text)
  await button(page, '发送消息').click()
  if (options.ai) {
    const approve = page.getByRole('dialog', { name: '确认发送给 AI' })
    if (options.context) await approve.getByLabel(/同时发送本次问题相关/).check()
    if (options.history) await approve.getByLabel(/同时发送与问题相关的历史指标/).check()
    await button(approve, '确认发送').click()
  }
  if (!options.fails) await page.locator('.chat-composer textarea').and(page.locator(':enabled')).waitFor()
  return userMessage(page, text)
}
async function extractMessage(page, message) {
  await button(message, '提取健康事实').click()
  await extract(page).getByLabel('将发送的原句').waitFor()
  await extract(page).getByLabel('本次发送这段原句').check()
  await button(extract(page), '提取待确认记忆').click()
}
async function confirmCandidate(page, name) {
  await button(card(page, name), '核对记录').click()
  await dialog(page).getByLabel('我已核对来源和记录内容').check()
  await button(dialog(page), '保存记录').click()
  await button(page, '查看已确认档案').waitFor()
}
async function discard(page, name, candidate) {
  await button(card(page, name), candidate ? '拒绝候选' : '撤销记录').click()
  await dialog(page).getByLabel(candidate ? '拒绝原因' : '撤销原因').fill('合成场景核对后撤回')
  await button(dialog(page), candidate ? '确认拒绝候选' : '确认撤销记录').click()
  await dialog(page).waitFor({ state: 'hidden' })
}

async function exercise(browser) {
  const owner = await browser.newPage({ viewport: { width: 1200, height: 930 } })
  const guest = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  const errors = []
  for (const page of [owner, guest]) {
    page.setDefaultTimeout(18000)
    page.on('pageerror', error => errors.push(error.message))
  }
  assert.deepEqual(await ok(await owner.request.get(url('/stage2-fixture/ready'))), { test: true, database: 'synthetic-browser.db' })
  await login(owner, 'demo')
  await chat(owner)
  await choose(owner, '我')
  const members = await ok(await owner.request.get(url('/api/v1/members')))
  const self = members.find(row => row.relation === '本人')
  const father = members.find(row => row.relation === '父亲')
  const root = url('/api/v1/members/' + self.id + '/')
  const fatherRoot = url('/api/v1/members/' + father.id + '/')
  const calls = () => owner.request.get(url('/stage3d-fixture/model-calls')).then(ok)
  const extractionCalls = async () => (await ok(await owner.request.get(url('/stage4b-fixture/extraction-calls')))).requests
  const list = () => owner.request.get(root + 'health-facts').then(ok)
  const preview = query => owner.request.post(root + 'health-context/preview', { data: { query } }).then(ok)
  const before = await calls()

  const combined = await send(owner, multiple)
  await button(combined, '提取健康事实').click()
  const panel = extract(owner)
  await panel.getByLabel('我同意向 Gemini 发送逐次选定的对话原句').check()
  await button(panel, '保存外传同意').click()
  assert.equal(await panel.getByLabel('将发送的原句').inputValue(), multiple)
  assert.equal(await extractionCalls(), 0)
  await photo(owner, '01-selected-turn-consent.png')

  await owner.route('**/health-memory/extraction/candidates', async route => {
    assert.equal((await route.fetch()).status(), 200)
    await route.abort('failed')
  }, { times: 1 })
  await panel.getByLabel('本次发送这段原句').check()
  await button(panel, '提取待确认记忆').click()
  await panel.getByRole('alert').waitFor()
  await panel.getByLabel('本次发送这段原句').check()
  await button(panel, '提取待确认记忆').click()
  await panel.getByText('已有对应候选或档案。').waitFor()
  await card(owner, '合成病史甲').scrollIntoViewIfNeeded()
  assert.equal(await extractionCalls(), 1)
  assert.equal((await list()).facts.filter(row => row.confirmation === 'pending').length, 4)
  assert.equal((await preview('核对合成病史甲')).items.length, 0)
  assert.equal((await ok(await owner.request.get(fatherRoot + 'health-facts'))).facts.length, 0)
  await photo(owner, '02-candidates-after-network-retry.png')

  await discard(owner, '合成药品丙', true)
  await confirmCandidate(owner, '合成家族病史乙')
  await confirmCandidate(owner, '合成病史甲')
  await confirmCandidate(owner, '轮班')
  await button(owner, '查看已确认档案').click()
  const barrier = card(facts(owner), '轮班')
  await barrier.waitFor()
  assert.equal((await owner.evaluate(() => document.activeElement?.id)).startsWith('health-fact-'), true)
  await button(barrier, '打开原对话').click()
  await userMessage(owner, multiple).waitFor()
  await photo(owner, '03-return-to-original-chat.png')
  assert.deepEqual(await calls(), before)

  await button(owner, '新建对话').click()
  const probe = '请结合我的健康档案说明合成病史甲的登记来源。'
  await send(owner, probe, { ai: true, context: true })
  const source = owner.locator('.chat-message.assistant').last()
  await source.getByText('引用的健康档案').click()
  await source.getByText(/未经临床核验/).waitFor()
  assert.deepEqual((await calls()).chat_fact_names, ['合成病史甲'])
  await photo(owner, '04-cross-chat-citation.png')
  await button(source, '查看档案记录').click()
  const clinical = card(facts(owner), '合成病史甲')
  await clinical.waitFor()
  await button(clinical, '更正记录').click()
  await dialog(owner).getByLabel('变更原因').fill('合成更正，核对来源')
  await dialog(owner).getByLabel('事件或开始时间').fill('2020')
  await dialog(owner).getByLabel('我已核对来源和记录内容').check()
  await button(dialog(owner), '保存记录').click()
  await dialog(owner).waitFor({ state: 'hidden' })
  await chat(owner)
  await owner.getByText(/这条回复的档案依据已更新/).waitFor()

  await ok(await owner.request.post(root + 'observations', { data: { code: 'ldl', value: 3.1,
    measured_at: '2025-05-11T08:00:00+08:00', condition: '空腹' } }))
  await send(owner, '请查看我的低密度脂蛋白胆固醇（LDL-C）指标的历史测量记录。', { ai: true, history: true })
  const reading = owner.locator('.chat-message.assistant').last()
  await reading.getByText('回答中可核对的历史读数').click()
  await reading.getByText(/2025-05-11.*3.1.*空腹/).waitFor()
  await photo(owner, '09-historical-reading-source.png')

  const opposite = await send(owner, '我没有合成病史甲。')
  await extractMessage(owner, opposite)
  await confirmCandidate(owner, '合成病史甲')
  await button(owner, '查看已确认档案').click()
  const conflict = facts(owner).getByText(/存在冲突/)
  await conflict.first().waitFor()
  assert.equal((await preview('核对合成病史甲')).items.length, 0)
  await discard(owner, '合成家族病史乙', false)
  assert.equal((await preview('核对父亲合成家族病史乙')).items.length, 0)

  await chat(owner)
  const prior = await calls()
  const localText = '请帮我安排轮班时记录，最多五分钟。只在本地处理。'
  const local = await send(owner, localText, { ai: true, context: true })
  await button(local, '用这条需求制定计划').click()
  await button(owner, '选择健康资料').click()
  await owner.getByLabel(/结合近期趋势、执行反馈/).check()
  await button(owner, '填写执行偏好').click()
  assert.equal(await owner.getByLabel('本次执行限制（选填）').inputValue(), localText)
  assert.equal(await button(owner, '生成 AI 草稿').count(), 0)
  const draftResponse = owner.waitForResponse(response => response.url().endsWith('/plan-wizard/drafts') && response.request().method() === 'POST')
  await button(owner, '使用本地建议').click()
  const draft = await ok(await draftResponse)
  assert.equal(draft.timing_constraints.daily_minutes, 5)
  assert.deepEqual(await ok(await owner.request.get(root + 'plans')), [])
  await photo(owner, '05-chat-plan-draft.png')
  await owner.getByLabel('我已核对任务和执行日期').check()
  await button(owner, '确认并创建计划').click()
  await owner.getByText(/已创建.*项计划/).waitFor()
  assert((await ok(await owner.request.get(root + 'plans'))).length > 0)
  assert.deepEqual(await calls(), prior)

  await chat(owner)
  const planTurn = '我想按轮班记录日常活动，每天最多五分钟。'
  const selectedTurn = await send(owner, planTurn)
  await button(selectedTurn, '用这条需求制定计划').click()
  await owner.getByRole('radio', { name: /^日常活动/ }).check()
  await button(owner, '选择健康资料').click()
  await owner.getByLabel(/结合近期趋势、执行反馈/).check()
  await button(owner, '填写执行偏好').click()
  await owner.getByLabel(/活动限制或近期不适/).selectOption('unsure')
  await owner.getByLabel('同意发送以上资料以生成草稿').check()
  const aiResponse = owner.waitForResponse(response => response.url().endsWith('/plan-wizard/drafts') && response.request().method() === 'POST')
  await button(owner, '生成 AI 草稿').click()
  const modelDraft = await ok(await aiResponse)
  assert.equal(modelDraft.timing_constraints.daily_minutes, 5)
  assert(modelDraft.structured_fact_sources.some(row => row.name === '轮班'))
  await owner.getByRole('heading', { name: 'AI 计划草稿预览' }).waitFor()
  await owner.getByText('参考的健康档案', { exact: true }).click()
  await owner.getByText(/该档案成员.*轮班.*已确认的对话填报/).waitFor()
  await photo(owner, '10-authorized-plan-context.png')

  await chat(owner)
  await send(owner, '请做一次模型连接失败演练。', { ai: true, fails: true })
  await owner.getByText('模型连接失败，请稍后重试。', { exact: true }).waitFor()
  const failure = await send(owner, '我要做一次提取连接失败演练。')
  await extractMessage(owner, failure)
  await extract(owner).getByRole('alert').waitFor()
  await button(owner, '查看或手动维护健康档案').click()
  await button(facts(owner), '新增病史').click()
  await dialog(owner).getByLabel('记录名称').fill('模型不可用时手动登记')
  await dialog(owner).getByLabel('我已核对来源和记录内容').check()
  await button(dialog(owner), '保存记录').click()
  await card(facts(owner), '模型不可用时手动登记').waitFor()
  await photo(owner, '06-profile-available-after-model-failure.png')

  const grant = await ok(await owner.request.post(root + 'grants', { data: { username: 'family', scope: 'read' } }))
  const grants = await ok(await owner.request.get(root + 'grants'))
  await login(guest, 'family')
  await button(nav(guest), '我的').click()
  await button(guest, '我的家人').click()
  await button(guest.locator('.member-grid'), /本人.*演示档案/).click()
  await archive(guest)
  const mobileFact = card(facts(guest), '轮班')
  await mobileFact.scrollIntoViewIfNeeded()
  assert.equal(await facts(guest).getByRole('button', { name: '打开原对话' }).count(), 0)
  assert.equal(await facts(guest).getByRole('button', { name: '新增病史' }).count(), 0)
  await photo(guest, '07-mobile-authorized-profile.png')
  const grantId = grant.id || grants.find(row => row.scope === 'read').id
  await ok(await owner.request.delete(root + 'grants/' + grantId))
  assert.equal((await guest.request.get(root + 'health-facts')).status(), 403)
  await guest.evaluate(() => window.dispatchEvent(new Event('focus')))
  await card(facts(guest), '轮班').waitFor({ state: 'detached' })
  await photo(guest, '08-mobile-revoked.png')
  assert.deepEqual(errors, [])
  console.log(JSON.stringify({ result: 'PASS', extractionMockCalls: await extractionCalls(), mockModel: await calls(), realExternalCalls: 0 }))
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await exercise(browser) } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })

