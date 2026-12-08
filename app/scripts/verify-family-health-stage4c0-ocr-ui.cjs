// Chromium verification for the isolated 8774 real Gemini fixture.
process.env.PW_TEST_SCREENSHOT_NO_FONTS_READY = '1'
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const base = 'http://127.0.0.1:8774'
const name = '4c0-ocr-date-browser.png'
const source = '.runtime/family-health-stage4c/date-ocr/baseline-original.png'
const output = process.env.FAMILY_HEALTH_UI_OUTPUT
const button = (context, name) => context.getByRole('button', { name, exact: typeof name === 'string' })

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.FAMILY_HEALTH_BROWSER, headless: true })
  try {
    const page = await browser.newPage({ viewport: { width: 1240, height: 930 } })
    const ready = await (await page.request.get(base + '/stage4b1-fixture/ready')).json()
    assert.deepEqual(ready, { test: true, database: 'synthetic-stage4b1.db', model_mode: 'gemini' })
    await page.goto(base)
    await page.getByLabel('账号', { exact: true }).fill('demo')
    await page.getByLabel('密码', { exact: true }).fill('Health2026!')
    await page.getByLabel('验证码', { exact: true }).fill('ACD23')
    await button(page, '登录').click()
    const nav = page.getByRole('navigation', { name: '主导航' })
    await button(nav, '我的').click()
    await button(page, '我的家人').click()
    await button(page.locator('.member-grid'), /本人.*演示档案/).click()
    await button(nav, '小康').click()
    const raw = await fs.readFile(source)
    await page.getByLabel('小康报告文件上传').setInputFiles({ name, mimeType: 'image/png', buffer: raw })
    await button(page, '发送消息').click()
    await button(page, /查看报告原件与识别状态/).click()
    const detail = page.getByRole('dialog', { name: '病历报告详情' })
    await detail.getByText('原文件：' + name).waitFor()
    const date = detail.getByLabel('报告日期', { exact: true })
    assert.equal(await date.inputValue(), '')
    const original = await detail.getByRole('link', { name: '打开完整原件' }).getAttribute('href')
    assert.deepEqual(await (await page.request.get(base + original)).body(), raw)
    await button(detail, '云端识别').click()
    const consent = page.getByRole('dialog', { name: '确认发送原件进行云端识别' })
    await consent.getByText(/generativelanguage.googleapis.com/).waitFor()
    const start = Date.now()
    await button(consent, '确认发送并识别').click()
    let status
    const reportPath = base + original.replace(/\/file$/, '')
    for (let index = 0; index < 95; index += 1) {
      status = await (await page.request.get(reportPath)).json()
      if (['done', 'failed'].includes(status.vision_ocr_status)) break
      await new Promise(resolve => setTimeout(resolve, 1000))
    }
    const observations = await (await page.request.get(base + '/api/v1/members/3/observations')).json()
    const trace = { state: status?.vision_ocr_status, error: status?.vision_ocr_error, elapsed_ms: Date.now() - start,
      report_date: status?.report_date, name: status?.test_name, date_candidates: status?.date_candidates,
      sources: status?.indicators?.map(row => row.source),
      no_trusted_write: !observations.some(row => row.report_id === status?.id),
      original_preserved: raw.equals(await (await page.request.get(base + original)).body()) }
    await fs.mkdir(output, { recursive: true })
    await fs.writeFile(path.join(output, 'browser-result.json'), JSON.stringify(trace, null, 2))
    assert.equal(trace.state, 'done')
    assert.equal(trace.report_date, '2025-08-14')
    assert.equal(trace.name, '血脂检测')
    assert.equal(trace.original_preserved, true)
    assert.equal(trace.no_trusted_write, true)
    assert.deepEqual(trace.sources, ['LDL-C | 3.25 | mmol/L | 0.00-3.40', 'HDL-C | 1.32 | mmol/L | 1.00-2.00'])
    await detail.getByRole('button', { name: /2025-08-14.*Report date/ }).waitFor()
    assert.equal(await date.inputValue(), '2025-08-14')
    await detail.getByRole('button', { name: /2025-08-14.*Report date/ }).scrollIntoViewIfNeeded()
    await page.screenshot({ path: path.join(output, 'browser-english-date.png') })
    console.log(JSON.stringify(trace))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
