const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('Loopback fixture required')
const absolute = route => new URL(route, base).href
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const nav = page => page.getByRole('navigation', { name: '主导航' })
const dialog = page => page.locator('dialog[open]')
const quote = '我曾有合成病史甲。'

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

async function exercise(browser) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  page.setDefaultTimeout(15000)
  assert.deepEqual(await ok(await page.request.get(absolute('/stage2-fixture/ready'))),
    { test: true, database: 'synthetic-browser.db' })
  await page.goto(base.href)
  await page.getByLabel('账号', { exact: true }).fill('demo')
  await page.getByLabel('密码', { exact: true }).fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await page.getByLabel('验证码', { exact: true }).fill('ACD23')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await nav(page).getByRole('button', { name: '小康', exact: true }).click()
  await page.getByRole('button', { name: '切换当前成员' }).click()
  await page.getByRole('dialog', { name: '选择家庭成员' }).getByRole('button', { name: '切换到我' }).click()
  const input = page.getByLabel('向小康提问')
  await input.fill('帮我记住：' + quote)
  await page.getByRole('button', { name: '发送消息' }).click()
  await page.getByRole('button', { name: '确认保存这条记忆' }).waitFor()

  await openArchive(page)
  await page.getByRole('button', { name: '健康记忆', exact: true }).click()
  const panel = page.getByRole('region', { name: '从对话提取记忆' })
  await panel.getByLabel('我同意向 Gemini 发送逐次选定的对话原句').check()
  await panel.getByRole('button', { name: '保存外传同意' }).click()
  await panel.getByRole('button', { name: '选择本人对话' }).click()
  await panel.getByLabel('对话来源').selectOption({ label: '帮我记住：' + quote })
  await panel.getByLabel('将发送的原句').fill(quote)
  await panel.getByLabel('本次发送这段原句').check()
  await screenshot(page, '01-extraction-consent.png')
  await panel.getByRole('button', { name: '提取待确认记忆' }).click()
  await panel.getByText('已提取 1 条待确认记录。').waitFor()

  const path = absolute('/api/v1/members/3/health-context/preview')
  const preview = async () => ok(await page.request.post(path, { data: { query: '核对合成病史甲' } }))
  assert.deepEqual((await preview()).items, [])
  const candidate = page.getByRole('article', { name: '合成病史甲' })
  await candidate.getByText('AI 候选', { exact: false }).waitFor()
  await screenshot(page, '02-pending-candidate.png')
  await candidate.getByRole('button', { name: '核对记录' }).click()
  await dialog(page).getByLabel('变更原因').fill('合成浏览器场景核对原句')
  await dialog(page).getByLabel('我已核对来源和记录内容').check()
  await dialog(page).getByRole('button', { name: '保存记录' }).click()
  await dialog(page).waitFor({ state: 'hidden' })
  assert.equal((await preview()).items.length, 1)
  await panel.getByRole('button', { name: '撤回外传同意' }).click()
  await panel.getByText('已撤回外传同意。').waitFor()
  assert.equal(await panel.getByRole('button', { name: '选择本人对话' }).count(), 0)

  await openArchive(page)
  const clinical = page.getByRole('region', { name: '既往病史' }).getByRole('article', { name: '合成病史甲' })
  await clinical.getByRole('button', { name: '修改历史' }).click()
  await dialog(page).getByRole('article', { name: '版本 1' }).getByText('待确认').waitFor()
  await dialog(page).getByRole('article', { name: '版本 2' }).getByText('填报已确认').waitFor()
  await screenshot(page, '03-structured-history.png')
  assert.deepEqual(errors, [])
  console.log('PASS: consent, selected excerpt, pending, confirmation, context, revocation, structured fact revisions')
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await exercise(browser) }
  finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
