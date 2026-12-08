const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('Loopback fixture required')
const url = pathname => new URL(pathname, base).href
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const tag = Date.now().toString(36).slice(-5)
const memberName = '结构档案合成成员' + tag
const otherName = '空白档案合成成员' + tag
const medication = '合成用药甲'
const allergen = '合成过敏原甲'
const nav = page => page.getByRole('navigation', { name: '主导航' })
const archive = page => page.getByRole('region', { name: '结构化健康档案' })
const dialog = page => page.locator('dialog[open]')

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
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await nav(page).waitFor()
}

async function choose(page, name) {
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '我的家人' }).click()
  await page.locator('.member-grid').getByRole('button', { name: new RegExp(name) }).click()
}

async function openArchive(page) {
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '健康档案', exact: true }).click()
  await archive(page).getByRole('heading', { name: '用药记录', exact: true }).waitFor()
}

async function save(page, confirm = true) {
  if (confirm) await dialog(page).getByLabel('我已核对来源和记录内容').check()
  await dialog(page).getByRole('button', { name: '保存记录' }).click()
  await dialog(page).waitFor({ state: 'hidden' })
}

async function picture(page, name, selector) {
  if (!output) return
  await fs.mkdir(output, { recursive: true })
  const destination = path.join(output, name)
  if (selector) return selector.screenshot({ path: destination })
  await page.screenshot({ path: destination, fullPage: true })
}

async function exercise(browser) {
  const owner = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true })
  const guest = await browser.newPage({ viewport: { width: 1100, height: 900 } })
  const errors = []
  for (const page of [owner, guest]) {
    page.setDefaultTimeout(12000)
    page.on('pageerror', error => errors.push(error.message))
  }
  assert.deepEqual(await ok(await owner.request.get(url('/stage2-fixture/ready'))),
    { test: true, database: 'synthetic-browser.db' })
  await login(owner, 'demo')
  async function syntheticMember(name) {
    return ok(await owner.request.post(url('/api/v1/members'), {
      data: { name, relation: '测试成员', birthday: '1985-01-01' },
    }))
  }
  const { id } = await syntheticMember(memberName)
  await syntheticMember(otherName)
  const member = url('/api/v1/members/' + id)
  const facts = member + '/health-facts'
  const report = await ok(await owner.request.post(member + '/reports', { multipart: {
    file: { name: '合成来源原件.png', mimeType: 'image/png',
      buffer: Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), Buffer.from(memberName)]) },
  } }))
  await ok(await owner.request.post(url('/stage2-fixture/report/' + report.id), {
    data: { member_id: id, date: '2025-05-01' },
  }))
  await choose(owner, memberName)
  await openArchive(owner)
  const meds = archive(owner).getByRole('region', { name: '用药记录', exact: true })
  const allergies = archive(owner).getByRole('region', { name: '过敏记录', exact: true })
  await allergies.getByText('过敏情况未知，尚无已确认的填报。').waitFor()

  await meds.getByRole('button', { name: '新增用药' }).click()
  await dialog(owner).getByLabel('药品名称').fill(medication)
  await dialog(owner).getByLabel('剂量', { exact: true }).fill('1')
  await dialog(owner).getByLabel('剂量单位').fill('片')
  await dialog(owner).getByLabel('使用频率').fill('按本人记录')
  await dialog(owner).getByLabel('开始时间').fill('2025-04')
  await dialog(owner).getByLabel('来源说明').fill('仅供界面测试的合成自述')
  await picture(owner, '01-medication-mobile-form.png')
  await save(owner)
  const med = page => archive(page).getByRole('article', { name: medication })
  await med(owner).getByText('实际用药', { exact: true }).waitFor()
  await med(owner).getByText('本人自述', { exact: false }).waitFor()
  const fact = (await ok(await owner.request.get(facts))).facts[0]
  assert.equal(fact.record_type, 'actual_use')
  assert.equal(fact.confirmation, 'confirmed')

  await meds.getByRole('button', { name: '新增用药' }).click()
  await dialog(owner).getByLabel('记录类型').selectOption('prescribed')
  await dialog(owner).getByLabel('药品名称').fill('合成医嘱方案')
  await dialog(owner).getByLabel('信息来源').selectOption('report_reference')
  await dialog(owner).getByLabel('同一成员的报告原件').selectOption(String(report.id))
  await save(owner)
  const prescribed = meds.getByRole('article', { name: '合成医嘱方案' })
  await prescribed.getByText('医嘱方案', { exact: true }).waitFor()
  await prescribed.getByRole('link', { name: '原件 #' + report.id }).waitFor()
  const review = await ok(await owner.request.get(member + '/reports/' + report.id + '/review'))
  await ok(await owner.request.patch(member + '/reports/' + report.id + '/date', {
    data: { report_date: '2025-05-02', revision: review.revision },
  }))
  await owner.evaluate(() => window.dispatchEvent(new Event('focus')))
  await prescribed.getByText('原件已变更或当前不可用').waitFor()
  await prescribed.getByRole('button', { name: '更正记录' }).click()
  assert.equal(await dialog(owner).getByLabel('同一成员的报告原件').inputValue(), '')
  await dialog(owner).getByRole('button', { name: '关闭' }).click()

  await med(owner).getByRole('button', { name: '更正记录' }).click()
  await dialog(owner).getByLabel('记录状态').selectOption('stopped')
  await dialog(owner).getByLabel('停止时间').fill('2025-05-04')
  await dialog(owner).getByLabel('变更原因').fill('合成测试记录，成员补报停用')
  await save(owner)
  await archive(owner).getByText(/^已停止与撤销的记录/).click()
  await med(owner).getByText('已停止', { exact: true }).waitFor()
  await med(owner).getByRole('button', { name: '修改历史' }).click()
  await dialog(owner).getByRole('article', { name: '版本 1' }).getByText('当前', { exact: true }).waitFor()
  await dialog(owner).getByRole('article', { name: '版本 2' }).getByText('已停止', { exact: true }).waitFor()
  await picture(owner, '02-medication-history.png')
  await dialog(owner).getByRole('button', { name: '关闭' }).click()

  await allergies.getByRole('button', { name: '新增过敏' }).click()
  await dialog(owner).getByLabel('记录类型').selectOption('suspected')
  await dialog(owner).getByLabel('过敏原').fill(allergen)
  await dialog(owner).getByLabel('反应表现').fill('合成反应描述')
  await save(owner, false)
  assert.equal(await allergies.getByRole('article', { name: allergen }).count(), 0)
  await archive(owner).getByText(/^待确认记录（1）$/).click()
  const allergy = page => archive(page).getByRole('article', { name: allergen })
  await allergy(owner).getByText('疑似过敏', { exact: true }).waitFor()
  await allergy(owner).getByRole('button', { name: '核对记录' }).click()
  await dialog(owner).getByLabel('变更原因').fill('核对填报，保留疑似状态')
  await save(owner)
  await allergies.getByRole('article', { name: allergen }).getByText('填报已确认').waitFor()

  await allergies.getByRole('button', { name: '新增过敏' }).click()
  await dialog(owner).getByLabel('记录类型').selectOption('none_known')
  await save(owner)
  const denial = allergies.getByRole('article', { name: '自述无已知过敏' })
  await denial.getByText(/存在冲突/).waitFor()
  await picture(owner, '03-allergy-conflict.png', allergies)
  await denial.getByRole('button', { name: '撤销记录' }).click()
  await dialog(owner).getByLabel('撤销原因').fill('合成情景下的旧记录录入有误')
  await dialog(owner).getByRole('button', { name: '确认撤销记录' }).click()
  await dialog(owner).waitFor({ state: 'hidden' })
  await denial.waitFor({ state: 'detached' })

  await choose(owner, otherName)
  await openArchive(owner)
  await archive(owner).getByText('过敏情况未知，尚无已确认的填报。').waitFor()
  assert.equal(await med(owner).count(), 0)
  assert.equal(await allergy(owner).count(), 0)

  await choose(owner, memberName)
  await owner.getByLabel('授权账号').fill('family')
  await owner.getByLabel('授权范围').selectOption('read')
  await owner.getByRole('button', { name: '添加授权' }).click()
  const grant = owner.locator('.grant-row').filter({ hasText: 'family · 查看健康资料' })
  await grant.getByRole('button', { name: '撤销授权' }).waitFor()
  await login(guest, 'family')
  await choose(guest, memberName)
  await openArchive(guest)
  await allergy(guest).getByText('疑似过敏', { exact: true }).waitFor()
  assert.equal(await archive(guest).getByRole('button', { name: '新增用药' }).count(), 0)
  await allergy(guest).getByRole('button', { name: '修改历史' }).click()
  await dialog(guest).getByRole('article', { name: '版本 1' }).waitFor()
  await grant.getByRole('button', { name: '撤销授权' }).click()
  await owner.getByText('授权已撤销', { exact: true }).waitFor()
  await guest.bringToFront()
  await guest.evaluate(() => window.dispatchEvent(new Event('focus')))
  await dialog(guest).waitFor({ state: 'hidden' })
  await allergy(guest).waitFor({ state: 'detached' })
  const denied = await guest.request.get(facts + '/' + fact.id + '/history')
  assert.equal(denied.status(), 403)
  assert.match(denied.headers()['cache-control'], /no-store/)
  assert.equal((await guest.request.get(facts)).status(), 403)
  await picture(guest, '04-access-revoked.png')
  assert.deepEqual(errors, [])
  console.log('PASS: mobile medication and stale report source, stop history, allergy confirmation and conflict, member switch, read-only grant and revocation')
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try { await exercise(browser) }
  finally { await browser.close() }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
