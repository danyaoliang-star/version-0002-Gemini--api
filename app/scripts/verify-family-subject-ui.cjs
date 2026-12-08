const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1' || base.port === '50540') {
  throw new Error('A separate loopback test server is required')
}
const absolute = route => new URL(route, base).href
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const nav = page => page.getByRole('navigation', { name: '主导航' })
const dialog = page => page.locator('dialog[open]')
const disease = '合成家族病史乙'
const quote = '我父亲患有' + disease + '。'

async function ok(response) {
  assert.equal(response.status(), 200, await response.text())
  return response.json()
}

async function screenshot(page, name) {
  if (!output) return
  await fs.mkdir(output, { recursive: true })
  await page.screenshot({ path: path.join(output, name), fullPage: true })
}

async function openArchive(page) {
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '健康档案', exact: true }).click()
}

const memberUrl = id => '/api/v1/members/' + id

async function exercise(browser) {
  const page = await browser.newPage({ viewport: { width: 406, height: 868 }, isMobile: true, hasTouch: true })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  page.setDefaultTimeout(15000)
  assert.deepEqual(await ok(await page.request.get(absolute('/stage2-fixture/ready'))),
    { test: true, database: 'synthetic-browser.db' })
  assert.deepEqual(await ok(await page.request.get(absolute('/stage2-fixture/isolated-ui'))), { isolated_ui: true })
  await page.goto(base.href)
  await page.getByLabel('账号', { exact: true }).fill('demo')
  await page.getByLabel('密码', { exact: true }).fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await page.getByLabel('验证码', { exact: true }).fill('ACD23')
  await page.getByRole('button', { name: '登录', exact: true }).click()

  await nav(page).getByRole('button', { name: '小康', exact: true }).click()
  await page.getByRole('button', { name: '切换当前成员' }).click()
  await page.getByRole('dialog', { name: '选择家庭成员' }).getByRole('button', { name: '切换到我', exact: true }).click()
  await page.getByLabel('向小康提问').fill(quote)
  await page.getByRole('button', { name: '发送消息' }).click()
  const userMessage = page.locator('.chat-message.user').filter({ hasText: quote })
  await userMessage.getByRole('button', { name: '提取健康事实', exact: true }).click()

  const extraction = page.getByRole('region', { name: '从对话提取记忆' })
  await extraction.getByLabel('我同意向 Gemini 发送逐次选定的对话原句').check()
  await extraction.getByRole('button', { name: '保存外传同意' }).click()
  const sending = extraction.getByLabel('将发送的原句')
  await sending.waitFor()
  assert.equal(await sending.inputValue(), quote)
  await extraction.getByLabel('本次发送这段原句').check()
  await extraction.getByRole('button', { name: '提取待确认记忆' }).click()
  const candidate = page.getByRole('article', { name: disease, exact: true })
  await candidate.getByRole('button', { name: '核对记录' }).waitFor()
  await candidate.getByText('父亲', { exact: true }).waitFor()
  await candidate.getByText('未提供', { exact: true }).waitFor()
  await screenshot(page, '01-relative-candidate.png')
  const source = memberUrl(3)
  const father = memberUrl(1)
  const facts = async member => (await ok(await page.request.get(absolute(member + '/health-facts')))).facts
  const context = async (member, query) => ok(await page.request.post(absolute(member + '/health-context/preview'), { data: { query } }))
  assert.deepEqual(await facts(father), [])
  assert.deepEqual((await context(source, '父亲的病史')).items, [])
  await candidate.getByRole('button', { name: '核对记录' }).click()
  await dialog(page).getByLabel('变更原因').fill('合成浏览器场景核对家族原句')
  await dialog(page).getByLabel('我已核对来源和记录内容').check()
  await dialog(page).getByRole('button', { name: '保存记录' }).click()
  await dialog(page).waitFor({ state: 'hidden' })

  const confirmed = page.getByRole('region', { name: '已确认家族病史' }).getByRole('article', { name: disease })
  const link = confirmed.getByRole('button', { name: '另存到爸爸的个人病史' })
  await link.waitFor()
  assert.deepEqual(await facts(father), [])
  assert.equal((await context(source, '父亲的病史')).items[0].kind, 'family_history')
  assert.deepEqual((await context(source, '我自己的' + disease)).items, [])
  await link.click()
  const confirm = dialog(page).getByRole('button', { name: '确认写入个人病史' })
  assert.ok(await confirm.isDisabled())
  assert.deepEqual(await facts(father), [])
  await screenshot(page, '02-independent-write.png')
  await dialog(page).getByLabel('我同意将这条信息写入该成员档案').check()
  await confirm.click()
  await dialog(page).waitFor({ state: 'hidden' })
  await confirmed.getByText('已另存到爸爸的个人病史。').waitFor()

  await openArchive(page)
  await page.getByRole('button', { name: '切换到爸爸', exact: true }).click()
  const personal = page.getByRole('region', { name: '既往病史', exact: true })
  const derived = personal.getByRole('article', { name: disease }).filter({ hasText: '关联自家族病史' })
  await derived.getByText('未核验', { exact: true }).waitFor()
  assert.equal(await derived.getByText(quote, { exact: false }).count(), 0)
  const personalRecords = await facts(father)
  assert.equal(personalRecords.length, 1)
  assert.equal(personalRecords[0].source.kind, 'caregiver_report')
  assert.equal(personalRecords[0].source.message_id, undefined)
  await screenshot(page, '03-linked-target-fact.png')

  await personal.getByRole('button', { name: '新增病史', exact: true }).click()
  await dialog(page).getByLabel('记录类型').selectOption('denied_history')
  await dialog(page).getByLabel('记录名称').fill(disease)
  await dialog(page).getByLabel('我已核对来源和记录内容').check()
  await dialog(page).getByRole('button', { name: '保存记录' }).click()
  await dialog(page).waitFor({ state: 'hidden' })
  await derived.getByText('与同成员的其他记录存在冲突。', { exact: false }).waitFor()
  assert.equal((await facts(father)).length, 2)
  const conflict = await context(father, disease + '病史')
  assert.equal(conflict.needs_review, true)
  assert.deepEqual(conflict.items, [])
  await screenshot(page, '04-independent-conflict.png')

  await page.getByRole('button', { name: '切换到我', exact: true }).click()
  const relative = page.getByRole('region', { name: '家族病史', exact: true }).getByRole('article', { name: disease })
  await relative.getByRole('button', { name: '撤销记录' }).click()
  await dialog(page).getByLabel('撤销原因').fill('合成浏览器场景撤回原陈述')
  await dialog(page).getByRole('button', { name: '确认撤销记录' }).click()
  await dialog(page).waitFor({ state: 'hidden' })
  await page.getByRole('button', { name: '切换到爸爸', exact: true }).click()
  await derived.getByText('关联来源已变更或不可核对。请核对这条个人病史。').waitFor()
  assert.equal((await facts(father)).find(item => item.id === personalRecords[0].id).source_available, false)
  await screenshot(page, '05-derived-source-revoked.png')
  assert.deepEqual(errors, [])
  console.log('PASS: natural utterance, two confirmations, family scope, conflict and invalidation')
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await exercise(browser) }
  finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
