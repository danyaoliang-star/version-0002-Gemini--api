process.env.PW_TEST_SCREENSHOT_NO_FONTS_READY = '1'
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('Loopback fixture required')
const url = endpoint => new URL(endpoint, base).href
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const button = (page, name) => page.getByRole('button', { name, exact: typeof name === 'string' })
const nav = page => page.getByRole('navigation', { name: '主导航' })
const modal = page => page.locator('dialog[open]')
const root = url('/api/v1/members/3/')

async function ok(response) {
  assert.equal(response.status(), 200, await response.text())
  return response.json()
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
async function chooseSelf(page) {
  await button(nav(page), '我的').click()
  await button(page, '我的家人').click()
  await button(page.locator('.member-grid'), /本人.*演示档案/).click()
}
async function ask(page, content) {
  await page.getByLabel('向小康提问').fill(content)
  const result = page.waitForResponse(response => response.url().endsWith('/assistant/messages')
    && response.request().method() === 'POST')
  await button(page, '发送消息').click()
  const response = await result
  assert.equal(response.status(), 200)
  const data = response.request().postDataJSON()
  let pair
  for (let attempt = 0; attempt < 15 && !pair; attempt += 1) {
    const rows = await ok(await page.request.get(root + 'assistant/messages', { params: { conversation_id: data.conversation_id } }))
    const index = rows.findLastIndex(row => row.role === 'user' && row.content === content)
    if (index >= 0 && rows[index + 1]?.role === 'assistant') pair = rows.slice(index, index + 2)
    if (!pair) await new Promise(resolve => setTimeout(resolve, 100))
  }
  assert(pair, 'Expected the chat endpoint to persist its completed user and assistant turns')
  const [user, reply] = pair
  return { content, method: response.request().method(), path: new URL(response.url()).pathname,
    status: response.status(), mode: reply.mode, localOnly: !!user.local_only,
    hadModelDestination: !!data.model_destination }
}
async function photo(page, filename) {
  if (!output) return
  await fs.mkdir(output, { recursive: true })
  await page.screenshot({ path: path.join(output, filename) })
}
async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  const errors = []
  const privacyTrace = []
  try {
    const desktop = await browser.newPage({ viewport: { width: 1240, height: 930 } })
    const mobile = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
    for (const page of [desktop, mobile]) {
      page.setDefaultTimeout(15000)
      page.on('pageerror', error => errors.push(error.message))
    }
    assert.deepEqual(await ok(await desktop.request.get(url('/stage4b1-fixture/ready'))),
      { test: true, database: 'synthetic-stage4b1.db', model_mode: 'controlled' })
    await login(desktop, 'demo')
    await chooseSelf(desktop)
    await button(nav(desktop), '小康').click()
    const counts = () => desktop.request.get(url('/stage4b1-fixture/counts')).then(ok)
    const start = await counts()
    const probe = Object.hasOwn(start, 'model_http')
    const consentDialog = desktop.getByRole('dialog', { name: '确认发送给 AI' })
    if (probe) {
      const status = await ok(await desktop.request.get(url('/api/v1/assistant/status')))
      assert.equal(status.configured, true)
      assert.equal(status.memory_destination, url('/stage4b1-fixture/model'))
      await button(desktop, 'AI').click()
      const beforePrivacy = await counts()
      const privacy = await ask(desktop, '仅在本地处理，不要将我的健康资料发送给外部AI')
      assert.equal(privacy.mode, 'local_privacy')
      assert.equal(privacy.localOnly, true)
      assert.equal(privacy.hadModelDestination, false)
      assert.equal(await consentDialog.isVisible(), false)
      await desktop.getByText(/本次指令没有更改长期外传同意/).waitFor()
      assert.deepEqual(await counts(), beforePrivacy)
      privacyTrace.push(privacy)
      await photo(desktop, '05-configured-model-local-privacy.png')
      await button(desktop, '本地档案').click()
      const request = await ask(desktop, '帮我制定一个适合我的运动计划，每天最多只有五分钟')
      assert.equal(request.mode, 'plan_create')
      const initialWizard = desktop.getByRole('region', { name: '小康计划向导' })
      await initialWizard.waitFor()
      assert.equal((await counts()).drafts, beforePrivacy.drafts)
      privacyTrace.push(request)
      await photo(desktop, '06-desktop-plan-from-natural-request.png')
      await button(nav(desktop), '小康').click()
    }
    const beforeScope = await counts()
    await ask(desktop, 'Redis 为何响应这么快？')
    await desktop.getByText(/这个问题超出小康目前的服务范围/).waitFor()
    const scopeQuestion = desktop.locator('.chat-message.user').filter({ hasText: 'Redis 为何响应这么快？' })
    assert.equal(await button(scopeQuestion, '提取健康事实').count(), 0)
    assert.deepEqual(await counts(), beforeScope)
    await photo(desktop, '01-non-health-scope.png')

    if (probe) {
      const statement = await ask(desktop, '我这周倒班，凌晨两点才睡，运动时间不固定。')
      assert.equal(statement.mode, 'health_statement')
      await desktop.getByText(/你提到自己的班次、睡眠作息、活动安排/).waitFor()
      const family = await ask(desktop, '我父亲患有糖尿病，我母亲以前发生过脑梗。')
      assert.equal(family.mode, 'memory')
      await desktop.getByText(/核对家族病史/).last().waitFor()
      privacyTrace.push(statement, family)
    }
    const statement = '我最近白天睡觉，我轮班时间又改了。'
    await ask(desktop, statement)
    await desktop.getByText(/你在更新班次、睡眠作息/).waitFor()
    const msg = desktop.locator('.chat-message.user').filter({ hasText: statement }).last()
    await button(msg, '查看并更正已有记录').waitFor()
    await button(msg, '提取健康事实').click()
    const extract = desktop.getByRole('region', { name: '从对话提取记忆' })
    await extract.getByLabel('我同意向 Gemini 发送逐次选定的对话原句').check()
    await button(extract, '保存外传同意').click()
    assert.equal(await extract.getByLabel('将发送的原句').inputValue(), statement)
    await extract.getByLabel('本次发送这段原句').check()
    await button(extract, '提取待确认记忆').click()
    await extract.getByText(/已提取 1 条待确认记录/).waitFor()
    const fact = desktop.getByRole('article', { name: '轮班', exact: true })
    await fact.scrollIntoViewIfNeeded()
    const firstRecords = await ok(await desktop.request.get(root + 'health-facts'))
    assert.equal(firstRecords.facts.filter(record => record.data.name === '轮班' && record.confirmation === 'confirmed').length, 1)
    assert.equal(firstRecords.facts.filter(record => record.data.name === '轮班' && record.confirmation === 'pending').length, 1)
    await photo(desktop, '02-natural-correction-candidate.png')
    await button(fact, '拒绝候选').click()
    await modal(desktop).getByLabel('拒绝原因').fill('保留现行记录')
    await button(modal(desktop), '确认拒绝候选').click()
    await desktop.getByText(/候选已拒绝/).waitFor()

    await login(mobile, 'demo')
    await chooseSelf(mobile)
    await button(nav(mobile), '小康').click()
    if (probe) await button(mobile, '本地档案').click()
    const afterChoose = await counts()
    const lookup = await ask(mobile, '我今天有什么运动计划？')
    assert.equal(lookup.mode, 'plan_lookup')
    await mobile.getByText(/观察上班日的作息/).first().waitFor()
    assert.equal((await counts()).drafts, afterChoose.drafts)
    const plansBefore = await ok(await mobile.request.get(root + 'plans'))
    if (probe) await button(mobile, 'AI').click()
    const compound = await ask(mobile, probe ? '仅在本地处理，帮我制定运动计划。我轮班，每天最多只有五分钟。'
      : '能帮我设计一个运动计划吗？我轮班，每天最多五分钟。只在本地处理。')
    assert.equal(compound.mode, 'plan_create')
    assert.equal(compound.localOnly, true)
    assert.equal(compound.hadModelDestination, false)
    if (probe) privacyTrace.push(lookup, compound)
    const wizard = mobile.getByRole('region', { name: '小康计划向导' })
    await wizard.waitFor()
    await wizard.getByRole('radio', { name: /^日常活动/ }).check()
    await button(wizard, '选择健康资料').click()
    await wizard.getByLabel(/结合近期趋势、执行反馈/).check()
    await button(wizard, '填写执行偏好').click()
    await wizard.getByLabel(/活动限制或近期不适/).selectOption('unsure')
    await wizard.getByText('这条对话要求仅在本地处理。').waitFor()
    assert.equal(await button(wizard, '生成 AI 草稿').count(), 0)
    assert.equal((await counts()).drafts, afterChoose.drafts)
    const draftResponse = mobile.waitForResponse(response => response.url().endsWith('/plan-wizard/drafts')
      && response.request().method() === 'POST')
    await button(wizard, '使用本地建议').click()
    await wizard.getByRole('heading', { name: '本地计划草稿预览' }).waitFor()
    assert.equal((await ok(await draftResponse)).timing_constraints.daily_minutes, 5)
    await wizard.getByText('参考的健康档案', { exact: true }).first().click()
    await wizard.getByText(/该档案成员.*轮班/).first().scrollIntoViewIfNeeded()
    assert.equal((await ok(await mobile.request.get(root + 'plans'))).length, plansBefore.length)
    await photo(mobile, '03-mobile-plan-draft.png')
    await wizard.getByLabel('我已核对任务和执行日期').check()
    await button(wizard, '确认并创建计划').click()
    await wizard.getByText(/已创建.*项计划/).waitFor()

    await button(nav(mobile), '小康').click()
    const png = await mobile.evaluate(() => {
      const canvas = document.createElement('canvas')
      canvas.width = 330; canvas.height = 140
      const context = canvas.getContext('2d')
      context.fillStyle = 'white'; context.fillRect(0, 0, 330, 140)
      context.fillStyle = 'black'; context.fillText('Synthetic report, LDL-C 3.25 mmol/L', 8, 38)
      return canvas.toDataURL('image/png').split(',')[1]
    })
    const bytes = Buffer.from(png, 'base64')
    await mobile.getByLabel('小康报告文件上传').setInputFiles({ name: '4B1合成OCR失败演练.png', mimeType: 'image/png', buffer: bytes })
    const beforeArchive = await counts()
    await button(mobile, '发送消息').click()
    await button(mobile, /查看报告原件与识别状态/).click()
    const detail = mobile.getByRole('dialog', { name: '病历报告详情' })
    await detail.getByText('原文件：4B1合成OCR失败演练.png').waitFor()
    assert.equal((await counts()).ocr_pages, beforeArchive.ocr_pages)
    const original = await detail.getByRole('link', { name: '打开完整原件' }).getAttribute('href')
    assert.deepEqual(await (await mobile.request.get(url(original))).body(), bytes)
    await button(detail, '云端识别').click()
    const consent = mobile.getByRole('dialog', { name: '确认发送原件进行云端识别' })
    await consent.getByText(/generativelanguage.googleapis.com/).waitFor()
    await button(consent, '确认发送并识别').click()
    await detail.getByText('演示识别失败。原件已归档。', { exact: true }).waitFor()
    await button(detail, '重新识别').waitFor()
    await button(detail, '对照原件人工入档').waitFor()
    assert.deepEqual(await (await mobile.request.get(url(original))).body(), bytes)
    const observations = await ok(await mobile.request.get(root + 'observations'))
    const reportId = Number(original.split('/').at(-2))
    assert(!observations.some(row => row.report_id === reportId))
    await photo(mobile, '04-mobile-ocr-failure-keeps-file.png')
    const end = await counts()
    assert.equal(end.model, 0)
    assert.equal(end.extraction - start.extraction, 1)
    assert.equal(end.ocr_pages - start.ocr_pages, 1)
    assert.equal(end.drafts - start.drafts, 1)
    assert.deepEqual(errors, [])
    let sentControl
    if (probe) {
      assert.equal(end.model_http, 0)
      await button(nav(desktop), '小康').click()
      await button(desktop, 'AI').click()
      await desktop.getByLabel('向小康提问').fill('你好')
      await button(desktop, '发送消息').click()
      await consentDialog.waitFor()
      await button(consentDialog, '确认发送').click()
      await desktop.getByText('模型请求较多，请稍后再试').first().waitFor()
      sentControl = await counts()
      assert.equal(sentControl.model_http - end.model_http, 1)
      assert.equal(sentControl.model - end.model, 1)
    }
    const result = { result: 'PASS', modelMode: 'controlled', start, end, realExternalCalls: 0,
      viewports: { desktop: desktop.viewportSize(), mobile: mobile.viewportSize() },
      ...(probe ? { privacyTrace, sentControl } : {}) }
    await fs.writeFile(path.join(output, 'browser-results.json'), JSON.stringify(result, null, 2) + '\n')
    console.log(JSON.stringify(result))
  } finally {
    await browser.close()
  }
}
main().catch(error => { console.error(error); process.exitCode = 1 })

