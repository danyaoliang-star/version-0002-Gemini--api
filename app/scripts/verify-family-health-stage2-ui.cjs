const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('Loopback fixture required')
const url = pathname => new URL(pathname, base).href
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const name = '闭环合成成员' + Date.now().toString(36).slice(-5)
const today = new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' })
const nav = page => page.getByRole('navigation', { name: '主导航' })

async function ok(response) {
  assert.equal(response.status(), 200, await response.text())
  return response.json()
}

async function login(page, user) {
  await page.goto(base.href)
  await page.getByLabel('账号', { exact: true }).fill(user)
  await page.getByLabel('密码', { exact: true }).fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await page.getByLabel('验证码', { exact: true }).fill('ACD23')
  const loaded = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/members' && r.ok())
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await loaded
  await nav(page).waitFor()
}

async function family(page) {
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '我的家人' }).click()
  await page.locator('.member-grid').getByRole('button', { name: new RegExp(name) }).click()
}

async function picture(page, filename) {
  if (!output) return
  await fs.mkdir(output, { recursive: true })
  await page.screenshot({ path: path.join(output, filename), fullPage: true })
}

async function followups(page) {
  await nav(page).getByRole('button', { name: '健康', exact: true }).click()
  await page.getByRole('button', { name: /^复查提醒/ }).click()
}

async function exercise(browser) {
  const owner = await browser.newPage({ viewport: { width: 1180, height: 900 } })
  const guest = await browser.newPage({ viewport: { width: 1180, height: 900 } })
  const errors = []
  for (const page of [owner, guest]) {
    page.setDefaultTimeout(12000)
    page.on('pageerror', error => errors.push(error.message))
  }
  assert.deepEqual(await ok(await owner.request.get(url('/stage2-fixture/ready'))),
    { test: true, database: 'synthetic-browser.db' })
  await login(owner, 'demo')
  const { id } = await ok(await owner.request.post(url('/api/v1/members'), {
    data: { name, relation: '测试成员', birthday: '1985-01-01' },
  }))
  const root = url(`/api/v1/members/${id}/`)
  const report = await ok(await owner.request.post(root + 'reports', { multipart: {
    file: { name: '合成复查报告.png', mimeType: 'image/png',
      buffer: Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), Buffer.from(name)]) },
  } }))
  await ok(await owner.request.post(url('/stage2-fixture/report/' + report.id), {
    data: { member_id: id, date: today },
  }))
  await family(owner)
  await nav(owner).getByRole('button', { name: '健康', exact: true }).click()
  await owner.getByRole('button', { name: /^体检报告/ }).click()
  await owner.getByRole('button', { name: /合成复查报告/ }).first().click()
  await owner.getByRole('button', { name: '校对并批量入档' }).click()
  await owner.getByLabel('测量条件 1').selectOption('空腹')
  await owner.getByLabel(/我已核对所属成员/).check()
  await owner.getByRole('button', { name: '确认入档 1 项' }).click()
  await owner.getByRole('button', { name: '以这份报告制定计划' }).waitFor()
  await picture(owner, '00-seeded-ocr-confirmed.png')
  await owner.getByRole('button', { name: '完成', exact: true }).click()
  await owner.getByRole('button', { name: '关闭报告详情' }).click()
  await nav(owner).getByRole('button', { name: '计划', exact: true }).click()
  await owner.getByRole('button', { name: '制定新计划' }).click()
  await owner.getByRole('button', { name: 'AI 根据健康情况生成' }).click()
  await owner.getByRole('radio', { name: /^饮食习惯/ }).check()
  await owner.getByRole('button', { name: '选择健康资料' }).click()
  await owner.getByRole('checkbox', { name: /合成复查报告|LDL-C|低密度脂蛋白/ }).first().check()
  await owner.getByRole('checkbox', { name: /结合近期趋势/ }).check()
  await owner.getByRole('button', { name: '填写执行偏好' }).click()
  await owner.getByLabel('执行周期').selectOption('14')
  await owner.getByRole('button', { name: '使用本地建议' }).click()
  await owner.getByRole('heading', { name: '本地计划草稿预览' }).waitFor()
  assert.deepEqual(await ok(await owner.request.get(root + 'plans')), [])
  await picture(owner, '01-plan-draft.png')
  await owner.getByRole('checkbox', { name: '我已核对任务和执行日期' }).check()
  await owner.getByRole('button', { name: '确认并创建计划' }).click()
  await owner.getByText(/已创建.*项计划/).waitFor()
  await owner.getByRole('button', { name: /返回今日/ }).click()
  await owner.getByRole('button', { name: '记录一餐的搭配', exact: true }).click()
  await owner.getByRole('button', { name: '部分完成', exact: true }).click()
  await owner.getByLabel('饮食内容').fill('轮班时只记下了主食，下周晚上更方便。')
  await owner.getByRole('button', { name: '保存记录' }).click()
  await owner.getByText('记录已保存', { exact: true }).waitFor()
  const close = owner.locator('dialog[open]').getByRole('button', { name: /关闭/ })
  if (await close.count()) await close.click()
  await owner.getByRole('button', { name: '查看每周回顾' }).click()
  const weekly = owner.getByRole('region', { name: '计划周报' })
  await weekly.getByText('新增指标、健康目标与复查进度').click()
  await weekly.getByText(/3.8 mmol\/L/).waitFor()
  await weekly.getByText('用户记录的执行原因和备注').click()
  await weekly.getByText(/轮班时只记下/).waitFor()
  await picture(owner, '02-weekly-review.png')
  await weekly.getByText(/3.8 mmol\/L/).scrollIntoViewIfNeeded()
  await picture(owner, '02a-weekly-sources.png')
  await weekly.getByRole('button', { name: '根据本周表现调整下周计划' }).click()
  const draftItem = weekly.locator('fieldset').filter({ has: owner.getByLabel('计划名称').and(owner.locator('input')) }).first()
  await draftItem.getByLabel('计划名称').fill('晚班后记录一餐')
  await draftItem.getByLabel('调整原因').fill('改到更方便的晚间')
  await weekly.getByRole('button', { name: '确认并启用下周计划' }).click()
  await weekly.getByText(/已确认.*项计划/).waitFor()
  const plans = await ok(await owner.request.get(root + 'plans'))
  const adjusted = plans.find(row => row.title === '晚班后记录一餐' && row.has_adjustment)
  assert(adjusted)
  assert.deepEqual((await ok(await owner.request.get(root + `plans/${adjusted.id}/health-basis`))).report_ids, [report.id])
  assert(plans.some(row => row.logs.some(log => log.note.includes('轮班时只记下'))))

  await ok(await owner.request.put(root + 'health-inbox/subscription', {
    data: { followups: true, reviews: false, report_changes: false, lead_days: 7 },
  }))
  await followups(owner)
  await owner.getByRole('button', { name: '安排复查', exact: true }).click()
  await owner.getByLabel('复查事项').fill('合成血脂复查')
  await owner.getByLabel('日期依据').fill('合成门诊预约')
  await owner.getByLabel('适用条件').fill('遵照预约的空腹要求')
  await owner.getByRole('button', { name: '保存复查' }).click()
  await owner.getByText(/待确认/).waitFor()
  await owner.getByRole('button', { name: '确认复查安排' }).click()
  await owner.getByRole('button', { name: '登记复查结果' }).waitFor()
  await ok(await owner.request.post(url('/stage2-fixture/tick')))
  await ok(await owner.request.post(url('/stage2-fixture/tick')))
  const inbox = await ok(await owner.request.get(root + 'health-inbox'))
  assert.equal(inbox.cards.filter(card => card.kind === 'followup').length, 1)
  await owner.getByRole('button', { name: '登记复查结果' }).click()
  await owner.getByLabel('结果报告').selectOption(String(report.id))
  await owner.getByLabel('结果备注（自述）').fill('本人确认已完成预约。')
  await owner.getByRole('button', { name: '保存复查' }).click()
  await owner.getByLabel('显示历史').check()
  await owner.getByRole('button', { name: '查看结果报告' }).waitFor()
  await owner.getByRole('button', { name: '变更记录' }).click()
  await owner.getByText(/已完成 ·/).waitFor()
  await picture(owner, '03-followup-result.png')

  await nav(owner).getByRole('button', { name: '计划', exact: true }).click()
  await owner.getByRole('button', { name: '查看每周回顾' }).click()
  const resultReview = owner.getByRole('region', { name: '计划周报' })
  await resultReview.getByRole('heading', { name: '需要核对的复查结果' }).waitFor()
  await resultReview.getByText(/与安排复查的医务人员核对/).waitFor()
  assert.equal(await resultReview.getByText(/高于报告参考上限 3.4/).count(), 1)
  await resultReview.getByRole('heading', { name: '需要核对的复查结果' }).scrollIntoViewIfNeeded()
  await picture(owner, '03a-followup-weekly-review.png')

  await family(owner)
  await owner.getByLabel('授权范围').selectOption('read')
  await owner.getByRole('button', { name: '添加授权' }).click()
  const grant = owner.locator('.grant-row').filter({ hasText: '查看健康资料' })
  await grant.getByRole('button', { name: '撤销授权' }).waitFor()
  await login(guest, 'family')
  await family(guest)
  await followups(guest)
  await guest.getByLabel('显示历史').check()
  await guest.getByRole('button', { name: '查看结果报告' }).waitFor()
  await grant.getByRole('button', { name: '撤销授权' }).click()
  await owner.getByText('授权已撤销', { exact: true }).waitFor()
  assert.equal((await guest.request.get(root + 'care')).status(), 403)
  await guest.bringToFront()
  await guest.evaluate(() => window.dispatchEvent(new Event('focus')))
  await guest.getByRole('button', { name: '查看结果报告' }).waitFor({ state: 'detached' })
  assert.equal(await guest.getByText('本人确认已完成预约。', { exact: false }).count(), 0)
  await picture(guest, '04-revoked.png')
  assert.deepEqual(errors, [])
  console.log('PASS: report to plan, check-in, review, revision, deduplicated follow-up, results, access revocation')
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await exercise(browser) }
  finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
