// Run against an isolated local demo app with the static bundle and test captcha.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const path = require('node:path')
const fs = require('node:fs/promises')

const base = new URL(process.env.FAMILY_HEALTH_TEST_URL)
if (base.hostname !== '127.0.0.1') throw new Error('A loopback fixture server is required')
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const name = '走势授权合成成员' + Date.now().toString(36).slice(-5)
const nav = page => page.getByRole('navigation', { name: '主导航' })

async function login(page, account) {
  await page.goto(base.href)
  await page.getByLabel('账号', { exact: true }).fill(account)
  await page.getByLabel('密码', { exact: true }).fill('Health2026!')
  await page.getByAltText('图形验证码').waitFor()
  await page.getByLabel('验证码', { exact: true }).fill('ACD23')
  const members = page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/members' && response.ok())
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await members
  await nav(page).waitFor()
  await page.getByText('正在读取成员档案…', { exact: true }).waitFor({ state: 'hidden' })
}

async function family(page) {
  await nav(page).getByRole('button', { name: '我的', exact: true }).click()
  await page.getByRole('button', { name: '我的家人' }).click()
  await page.locator('.member-grid').getByRole('button', { name: new RegExp(name) }).click()
}

async function savePicture(page, file) {
  if (output) {
    await fs.mkdir(output, { recursive: true })
    await page.screenshot({ path: path.join(output, file), fullPage: true })
  }
}

async function exercise(browser) {
  const owner = await browser.newPage({ viewport: { width: 1180, height: 900 } })
  const guest = await browser.newPage({ viewport: { width: 1180, height: 900 } })
  const errors = []
  for (const page of [owner, guest]) page.on('pageerror', error => errors.push(error.message))
  await login(owner, 'demo')
  const response = await owner.request.post(new URL('/api/v1/members', base).href, {
    data: { name, relation: '测试成员', birthday: '1985-01-01' },
  })
  assert.equal(response.status(), 200)
  const { id } = await response.json()
  const root = new URL(`/api/v1/members/${id}/`, base).href
  const dates = ['2026-08-01T09:00', '2026-09-01T09:00', '2026-09-02T09:00']
  for (const [index, value, diastolic, condition] of [[0, 140, 88, '家庭静息'], [1, 132, 79, '家庭静息'], [2, 158, null, '诊室']]) {
    const result = await owner.request.post(root + 'observations', {
      data: { code: 'sbp', value, diastolic, condition, measured_at: dates[index] },
    })
    assert.equal(result.status(), 200)
  }
  // This lower reading happens to share a timestamp with the unpaired clinic reading.
  const lower = await owner.request.post(root + 'observations', {
    data: { code: 'dbp', value: 99, condition: '诊室', measured_at: dates[2] },
  })
  assert.equal(lower.status(), 200)

  await family(owner)
  await owner.getByLabel('授权范围').selectOption('read')
  await owner.getByRole('button', { name: '添加授权' }).click()
  const grant = owner.locator('.grant-row').filter({ hasText: '查看健康资料' })
  await grant.getByRole('button', { name: '撤销授权' }).waitFor()
  await login(guest, 'family')
  await family(guest)
  await nav(guest).getByRole('button', { name: '健康', exact: true }).click()
  const metric = guest.getByRole('button', { name: /血压.*132\/79/ })
  await metric.waitFor()
  assert.match(await metric.innerText(), /较同条件上次.*-8\s*\/\s*-9/)
  assert.doesNotMatch(await metric.innerText(), /158\/99/)
  await metric.click()
  const chart = guest.getByRole('img', { name: '收缩压历史测量' })
  await chart.locator('canvas').first().waitFor()
  assert.equal(await chart.getAttribute('data-series-with-change'), '1')
  await guest.getByText(/测量条件、来源或方法不同，已分组展示/).waitFor()
  const conditions = guest.getByLabel('选择测量条件')
  await conditions.selectOption('诊室')
  assert.equal(await chart.getAttribute('data-series-with-change'), '0')
  await guest.getByText(/至少两条测量条件明确、口径一致/).waitFor()
  await conditions.selectOption('家庭静息')
  await guest.getByText(/140 → 132 mmHg/).waitFor()
  assert.equal(await chart.getAttribute('data-series-with-change'), '1')
  await savePicture(guest, 'comparable-home-pressure.png')

  await grant.getByRole('button', { name: '撤销授权' }).click()
  await owner.getByText('授权已撤销', { exact: true }).waitFor()
  const forbidden = await guest.request.get(root + 'observations?include_trends=true')
  assert.equal(forbidden.status(), 403)
  assert.equal(forbidden.headers()['cache-control'], 'private, no-store')
  assert.equal((await guest.request.get(root + 'memories')).status(), 403)
  await guest.bringToFront()
  await guest.evaluate(() => window.dispatchEvent(new Event('focus')))
  await chart.waitFor({ state: 'detached' })
  assert.equal(await guest.getByText(/140 → 132 mmHg/).count(), 0)
  await guest.reload()
  await nav(guest).waitFor()
  assert.equal(await guest.getByText(name, { exact: true }).count(), 0)
  await savePicture(guest, 'read-revoked.png')
  assert.deepEqual(errors, [])
  console.log('PASS: live login, grant, separated pressure series, unauthorized pair, revoke, refresh and reload')
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try {
    await exercise(browser)
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
