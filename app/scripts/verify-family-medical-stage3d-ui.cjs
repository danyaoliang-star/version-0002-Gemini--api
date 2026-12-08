const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1' || base.protocol !== 'http:') throw new Error('Loopback fixture required')
const url = pathname => new URL(pathname, base).href
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const memberName = '3D合成验收成员'
const medication = '合成核对药甲'
const firstQuestion = '我的合成核对药甲实际用药登记情况是什么？'
const followupQuestion = '我的合成核对药甲登记为在用，能证明过去每次都按时服吗？'
const nav = page => page.getByRole('navigation', { name: '主导航' })
const modal = page => page.locator('dialog[open]')

async function ok(response) {
  assert.equal(response.status(), 200, await response.text())
  return response.json()
}

async function capture(page, filename) {
  if (!output) return
  await fs.mkdir(output, { recursive: true })
  await page.screenshot({ path: path.join(output, filename) })
}

async function login(page) {
  await page.goto(base.href)
  await page.getByLabel('账号', { exact: true }).fill('demo')
  await page.getByLabel('密码', { exact: true }).fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await page.getByLabel('验证码', { exact: true }).fill('ACD23')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await nav(page).waitFor()
}

async function openArchive(page) {
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '健康档案', exact: true }).click()
  await page.getByRole('heading', { name: '用药记录', exact: true }).waitFor()
}

async function seedReport(page, member) {
  const root = '/api/v1/members/' + member
  const file = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZ1sAAAAASUVORK5CYII=', 'base64')
  const report = await ok(await page.request.post(url(root + '/reports'), { multipart: {
    file: { name: '3D合成血脂报告.png', mimeType: 'image/png', buffer: file },
  } }))
  const date = '2025-08-18'
  await ok(await page.request.post(url('/stage2-fixture/report/' + report.id), { data: { member_id: member, date } }))
  const review = await ok(await page.request.get(url(root + '/reports/' + report.id + '/review')))
  const items = review.candidates.filter(item => item.suggested).map(item => ({
    ...Object.fromEntries(['code', 'value', 'unit', 'ref_low', 'ref_high', 'source_index'].map(key => [key, item[key]])),
    condition: '空腹',
  }))
  assert.equal(items.length, 1)
  await ok(await page.request.post(url(root + '/reports/' + report.id + '/confirm'), {
    data: { revision: review.revision, report_date: date, confirmed: true, items },
  }))
  return report
}

async function createMedication(page) {
  await openArchive(page)
  await page.getByRole('button', { name: '新增用药', exact: true }).click()
  await modal(page).getByLabel('药品名称').fill(medication)
  await modal(page).getByLabel('开始时间').fill('2025-02')
  await modal(page).getByLabel('我已核对来源和记录内容').check()
  await modal(page).getByRole('button', { name: '保存记录', exact: true }).click()
  await modal(page).waitFor({ state: 'hidden' })
  await page.getByRole('article', { name: medication, exact: true }).waitFor()
}

async function ask(page, question) {
  await page.getByLabel('向小康提问').fill(question)
  await page.getByRole('button', { name: '发送消息', exact: true }).click()
  const consent = page.getByRole('dialog', { name: '确认发送给 AI' })
  await consent.getByRole('checkbox', { name: /已确认的健康档案/ }).check()
  const request = page.waitForRequest(item => item.method() === 'POST' && item.url().endsWith('/assistant/messages'))
  await consent.getByRole('button', { name: '确认发送', exact: true }).click()
  const payload = (await request).postDataJSON()
  assert.equal(payload.include_health_context, true)
  assert.equal(payload.content, question)
  await page.locator('.chat-message.assistant').filter({ hasText: '无法确认是否连续服用' }).last().waitFor()
  return payload
}

async function clickCitation(page, identifier) {
  const link = page.locator(`a.chat-citation[href$="-${identifier}"]`).last()
  await link.waitFor()
  const target = (await link.getAttribute('href')).slice(1)
  await link.click()
  await page.locator(`[id="${target}"]`).waitFor()
  assert.equal(await page.evaluate(() => document.activeElement?.id), target)
  assert.ok(await page.locator(`[id="${target}"]`).evaluate(element => element.closest('details')?.open))
}

async function exercise(browser) {
  const page = await browser.newPage({ viewport: { width: 412, height: 890 }, isMobile: true, hasTouch: true })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  page.setDefaultTimeout(16000)
  assert.deepEqual(await ok(await page.request.get(url('/stage2-fixture/ready'))), {
    test: true, database: 'synthetic-browser.db',
  })
  assert.deepEqual(await ok(await page.request.get(url('/stage2-fixture/isolated-ui'))), { isolated_ui: true })
  assert.deepEqual(await ok(await page.request.get(url('/stage3d-fixture/model-calls'))), { chat: 0, report: 0, review: 0, plan: 0 })
  await login(page)
  const { id } = await ok(await page.request.post(url('/api/v1/members'), {
    data: { name: memberName, relation: '测试成员', birthday: '1985-01-01' },
  }))
  const root = '/api/v1/members/' + id
  const report = await seedReport(page, id)
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '我的家人' }).click()
  await page.locator('.member-grid').getByRole('button', { name: new RegExp(memberName) }).click()
  await createMedication(page)
  const registry = await ok(await page.request.get(url(root + '/health-facts')))
  const fact = registry.facts.find(row => row.data.name === medication)
  assert.equal(fact.confirmation, 'confirmed')
  const factRef = 'FACT-' + String(fact.id).padStart(3, '0')

  await nav(page).getByRole('button', { name: '小康', exact: true }).click()
  const first = await ask(page, firstQuestion)
  await page.getByRole('button', { name: '新建对话', exact: true }).click()
  const second = await ask(page, followupQuestion)
  assert.notEqual(first.conversation_id, second.conversation_id)
  assert.equal(await page.getByText(firstQuestion, { exact: true }).count(), 0)
  await clickCitation(page, factRef)
  await page.getByText('档案成员自述', { exact: false }).waitFor()
  await capture(page, '01-cross-thread-fact-citation.png')
  console.log('PASS 跨会话取证、档案自述、点击定位')

  await nav(page).getByRole('button', { name: '健康', exact: true }).click()
  await page.getByRole('button', { name: /体检报告.*上传、解读与归档/ }).click()
  await page.locator('.folder-report').filter({ hasText: /3D合成血脂报告|低密度脂蛋白/ }).first().click()
  const reportDetail = page.getByRole('dialog', { name: '病历报告详情' })
  await reportDetail.getByRole('button', { name: '让小康分析这份报告' }).click()
  await page.getByRole('dialog', { name: '确认发送给 AI' }).getByRole('button', { name: '确认发送', exact: true }).click()
  await page.getByText(/这次报告记录的低密度脂蛋白胆固醇为 3.8 mmol/).waitFor()
  await clickCitation(page, 'REPORT-' + String(report.id).padStart(3, '0'))
  const reportChat = (await ok(await page.request.get(url(root + '/assistant/conversations'))))
    .find(row => row.id !== first.conversation_id && row.id !== second.conversation_id)
  assert.ok(reportChat)
  const reportMessages = await ok(await page.request.get(url(root + '/assistant/messages?conversation_id=' + reportChat.id)))
  const interpreted = reportMessages.find(message => message.role === 'assistant' && message.mode === 'model')
  assert.ok(interpreted?.content.includes('3.8 mmol/L'))
  assert.ok(!interpreted.content.includes('REPORT-888888'))
  assert.equal(interpreted.report_sources[0].report_id, report.id)
  await capture(page, '02-fixed-report-citation.png')
  console.log('PASS 固定报告入口、证据定位、占位引用未发布')

  await nav(page).getByRole('button', { name: '计划', exact: true }).click()
  await page.getByRole('button', { name: '制定新计划' }).click()
  await page.getByRole('button', { name: 'AI 根据健康情况生成' }).click()
  await page.getByRole('radio', { name: /^健康记录/ }).check()
  await page.getByRole('button', { name: '选择健康资料' }).click()
  await page.getByRole('checkbox', { name: /结合近期趋势/ }).check()
  await page.getByLabel('本次希望参考的档案或执行困难（可选）').fill('复诊前核对合成核对药甲实际用药并补充漏服信息')
  await page.getByRole('button', { name: '填写执行偏好' }).click()
  await page.getByRole('checkbox', { name: '同意发送以上资料以生成草稿' }).check()
  await page.getByRole('button', { name: '生成 AI 草稿', exact: true }).click()
  await page.getByRole('heading', { name: 'AI 计划草稿预览' }).waitFor()
  await page.getByText('整理一份用药核对清单', { exact: true }).waitFor()
  await page.getByText('只安排一次', { exact: false }).waitFor()
  await page.getByText('参考的健康档案', { exact: true }).click()
  await page.getByText(new RegExp(medication + ' · 档案成员自述')).waitFor()
  assert.deepEqual(await ok(await page.request.get(url(root + '/plans'))), [])
  await capture(page, '03-plan-contextual-draft.png')
  console.log('PASS 授权资料生成一次性计划草稿、来源可见、确认前不创建计划')

  await openArchive(page)
  await page.getByRole('article', { name: medication, exact: true }).getByRole('button', { name: '撤销记录' }).click()
  await modal(page).getByLabel('撤销原因').fill('撤回合成界面验收记录')
  await modal(page).getByRole('button', { name: '确认撤销记录', exact: true }).click()
  await modal(page).waitFor({ state: 'hidden' })
  const current = await ok(await page.request.get(url(root + '/health-facts')))
  assert.equal(current.facts.find(row => row.id === fact.id).confirmation, 'withdrawn')
  const chats = await ok(await page.request.get(url(root + '/assistant/conversations')))
  const secondChat = chats.find(row => row.id === second.conversation_id)
  await nav(page).getByRole('button', { name: '小康', exact: true }).click()
  await page.getByRole('button', { name: '打开对话列表' }).click()
  await page.getByRole('dialog', { name: '对话列表' }).getByRole('button', { name: secondChat.title, exact: true }).click()
  await page.getByText('这条回复的档案依据已更新，请查看当前资料或重新提问。', { exact: true }).waitFor()
  assert.equal(await page.locator(`a.chat-citation[href$="-${factRef}"]`).count(), 0)
  const old = await ok(await page.request.get(url(root + '/assistant/messages?conversation_id=' + second.conversation_id)))
  assert.ok(old.some(message => message.role === 'assistant' && message.analysis_stale === true))
  await capture(page, '04-revoked-old-reply.png')
  console.log('PASS 撤回事实、旧回复失效、旧引用不再展示')

  assert.deepEqual(errors, [])
  const calls = await ok(await page.request.get(url('/stage3d-fixture/model-calls')))
  assert.equal(calls.chat, 2)
  assert.ok(calls.report > 0 && calls.review > 0)
  assert.equal(calls.plan, 1)
  console.log('PASS 真实 Chrome、隔离真实 API/SQLite、可控模型调用 ' + JSON.stringify(calls))
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await exercise(browser) }
  finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
