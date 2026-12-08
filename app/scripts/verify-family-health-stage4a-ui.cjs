const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('Loopback fixture required')
const url = pathname => new URL(pathname, base).href
const today = new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' })
const memberName = '4A合成成员' + Date.now().toString(36).slice(-5)
const reportName = '4A人工核对原件.png'
const nav = page => page.getByRole('navigation', { name: '主导航' })
const button = (page, name) => page.getByRole('button', { name, exact: typeof name === 'string' })
const label = (page, name) => page.getByLabel(name, { exact: typeof name === 'string' })
const select = (page, name) => page.locator('label').filter({ hasText: name }).locator('select')

async function ok(response) {
  assert.equal(response.status(), 200, await response.text())
  return response.json()
}

async function login(page, username) {
  await page.goto(base.href)
  await label(page, '账号').fill(username)
  await label(page, '密码').fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await label(page, '验证码').fill('ACD23')
  await button(page, '登录').click()
  await nav(page).waitFor()
}

async function family(page, name = new RegExp(memberName)) {
  await button(nav(page), '我的').click()
  await button(page, /我的家人/).click()
  await page.locator('.member-grid').getByRole('button', { name }).click()
}

async function picture(page, file) {
  const output = process.env.FAMILY_HEALTH_UI_OUTPUT
  if (output) {
    await fs.mkdir(output, { recursive: true })
    await page.screenshot({ path: path.join(output, file), fullPage: false })
  }
}

async function run(browser) {
  const owner = await browser.newPage({ viewport: { width: 1200, height: 930 } })
  const guest = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  const errors = []
  for (const page of [owner, guest]) {
    page.setDefaultTimeout(15000)
    page.on('pageerror', error => errors.push(error.message))
  }
  assert.deepEqual(await ok(await owner.request.get(url('/stage2-fixture/ready'))), { test: true, database: 'synthetic-browser.db' })
  await login(owner, 'demo')
  const member = await ok(await owner.request.post(url('/api/v1/members'), { data: {
    name: memberName, relation: '测试成员', birthday: '1985-01-01',
  } }))
  const root = url(`/api/v1/members/${member.id}/`)
  await family(owner)
  assert.equal((await ok(await owner.request.get(url('/api/v1/assistant/status')))).configured, false)
  const png = await owner.evaluate(() => {
    const canvas = document.createElement('canvas')
    canvas.width = 440; canvas.height = 220
    const ctx = canvas.getContext('2d')
    ctx.fillStyle = 'white'; ctx.fillRect(0, 0, 440, 220)
    ctx.fillStyle = 'black'; ctx.font = '24px sans-serif'
    ctx.fillText('Synthetic laboratory report', 25, 65)
    ctx.fillText('LDL-C    3.8 mmol/L', 25, 140)
    ctx.font = '12px sans-serif'; ctx.fillText(Date.now().toString(), 25, 185)
    return canvas.toDataURL('image/png').split(',')[1]
  })
  const upload = { name: reportName, mimeType: 'image/png', buffer: Buffer.from(png, 'base64') }
  await label(owner, '病历夹文件上传').setInputFiles(upload)
  await owner.getByRole('dialog', { name: '病历报告详情' }).getByText(reportName, { exact: false }).waitFor()
  const [report] = await ok(await owner.request.get(root + 'reports'))
  assert.equal(report.ocr_status, 'failed')
  await owner.getByText('云端识别当前不可用，可对照原件人工入档。', { exact: true }).waitFor()
  await picture(owner, '00-archived-without-ocr.png')
  await button(owner, '对照原件人工入档').click()
  await label(owner, '本次检查／报告日期').fill(today)
  await button(owner, '添加人工核对指标').click()
  await label(owner, '指标项目 1').selectOption('ldl')
  await label(owner, '结果 1').fill('3.8')
  await label(owner, '单位 1').fill('mmol/L')
  await label(owner, '测量条件 1').selectOption('空腹')
  await label(owner, '参考上限 1').fill('3.4')
  await label(owner, /我已核对所属成员/).check()
  await button(owner, '确认入档 1 项').click()
  await button(owner, '以这份报告制定计划').waitFor()
  await picture(owner, '01-confirmed-report.png')
  const duplicate = await ok(await owner.request.post(root + 'reports', { multipart: { file: upload } }))
  assert.equal(duplicate.id, report.id)
  assert.equal(duplicate.duplicate, true)

  await button(owner, '以这份报告制定计划').click()
  await button(owner, '选择健康资料').click()
  await owner.getByText('已选中刚打开的报告。', { exact: false }).waitFor()
  assert(await owner.getByRole('checkbox', { name: /4A人工核对原件/ }).isChecked())
  await picture(owner, '02-report-in-plan.png')
  await button(owner, '填写执行偏好').click()
  await button(owner, '使用本地建议').click()
  await owner.getByRole('heading', { name: '本地计划草稿预览' }).waitFor()
  assert.deepEqual(await ok(await owner.request.get(root + 'plans')), [])
  await label(owner, '我已核对任务和执行日期').check()
  await button(owner, '确认并创建计划').click()
  await owner.getByText(/已创建.*项计划/).waitFor()
  const [plan] = await ok(await owner.request.get(root + 'plans'))
  assert.deepEqual((await ok(await owner.request.get(root + `plans/${plan.id}/health-basis`))).report_ids, [report.id])

  await button(nav(owner), '健康').click()
  await button(owner, /^体检报告/).click()
  await button(owner, /4A人工核对原件/).first().click()
  await button(owner, '关联这份报告安排复查').click()
  assert.equal(await select(owner, /^来源报告/).inputValue(), String(report.id))
  assert.equal(await label(owner, '计划日期').inputValue(), '')
  await label(owner, '复查事项').fill('合成报告复查')
  await label(owner, '计划日期').fill(today)
  await label(owner, '日期依据').fill('合成预约回执')
  await owner.route('**/care/followups', async route => {
    const response = await route.fetch()
    assert.equal(response.status(), 200)
    await route.abort('failed')
  }, { times: 1 })
  await button(owner, '保存复查').click()
  await owner.getByRole('alert').waitFor()
  await button(owner, '保存复查').click()
  await button(owner, '确认复查安排').click()
  await button(owner, '登记复查结果').click()
  await select(owner, /^结果报告/).selectOption(String(report.id))
  await button(owner, '保存复查').click()
  await button(owner, '查看结果报告').waitFor()
  const care = await ok(await owner.request.get(root + 'care'))
  assert.equal(care.followups.length, 1)
  assert.equal(care.followups[0].result_report_id, report.id)
  await picture(owner, '03-followup-result.png')

  await button(owner, '查看结果报告').click()
  await button(owner, '查看已入档指标').click()
  const recordId = (await ok(await owner.request.get(root + 'observations')))[0].id
  await button(owner, '修正历史指标').click()
  await label(owner, '结果 1').fill('3.9')
  await label(owner, /我已核对所属成员/).check()
  await button(owner, '确认入档 1 项').click()
  await owner.getByText('3.9', { exact: false }).first().waitFor()
  const [corrected] = await ok(await owner.request.get(root + 'observations'))
  assert.equal(corrected.id, recordId)
  assert.equal(corrected.value, 3.9)
  assert.equal((await ok(await owner.request.get(root + 'care'))).followups[0].result_stale, true)
  await button(owner, '查看趋势').click()
  await owner.getByRole('heading', { name: '健康指标趋势' }).waitFor()
  await picture(owner, '05-revised-trend.png')

  const self = (await ok(await owner.request.get(url('/api/v1/members')))).find(item => item.relation === '本人')
  const selfRoot = url(`/api/v1/members/${self.id}/`)
  const personalName = '本人独立档案-' + memberName.slice(-5) + '.png'
  const personal = await ok(await owner.request.post(selfRoot + 'reports', { multipart: { file: { ...upload, name: personalName } } }))
  assert.notEqual(personal.id, report.id)
  assert.equal((await owner.request.get(selfRoot + 'reports/' + report.id + '/file')).status(), 404)
  await family(owner, /本人.*演示档案/)
  await button(nav(owner), '我的').click()
  await button(owner, '健康档案').click()
  await button(owner, new RegExp(personalName)).click()
  const personalDetail = owner.getByRole('dialog', { name: '病历报告详情' })
  await personalDetail.getByText('原文件：' + personalName).waitFor()
  assert.equal(await personalDetail.getByRole('link', { name: '打开完整原件' }).getAttribute('href'), `/api/v1/members/${self.id}/reports/${personal.id}/file`)
  await picture(owner, '06-personal-archive.png')

  const grant = await ok(await owner.request.post(root + 'grants', { data: { username: 'family', scope: 'read' } }))
  const grantId = grant.id || (await ok(await owner.request.get(root + 'grants'))).find(item => item.scope === 'read').id
  await login(guest, 'family')
  await family(guest)
  await button(nav(guest), '健康').click()
  await button(guest, /^体检报告/).click()
  await button(guest, /4A人工核对原件/).first().click()
  const details = guest.getByRole('dialog', { name: '病历报告详情' })
  await details.waitFor()
  assert.equal(await button(guest, '以这份报告制定计划').count(), 0)
  await picture(guest, '04-mobile-authorized-report.png')
  await ok(await owner.request.delete(root + 'grants/' + grantId))
  assert.equal((await guest.request.get(root + 'reports/' + report.id + '/file')).status(), 403)
  await guest.reload()
  await nav(guest).waitFor()
  assert.equal(await guest.getByText(reportName, { exact: false }).count(), 0)
  assert.deepEqual(errors, [])
  console.log('PASS desktop and mobile: model-unavailable upload, report deduplication and correction, plan and follow-up handoff, lost response retry, result, personal archive, family isolation and revocation')
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await run(browser) } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
