// Requires the emulator QA backend and browser debug socket described in the M4 notes.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

async function main() {
  const address = new URL(process.env.JIAHE_QA_WEBVIEW_CDP || 'http://127.0.0.1:19222');
  assert.equal(address.hostname, '127.0.0.1');
  assert.ok(process.env.JIAHE_QA_WEBVIEW_SESSION_FILE, 'Configure the isolated QA session file.');
  const token = fs.readFileSync(process.env.JIAHE_QA_WEBVIEW_SESSION_FILE, 'utf8').trim();
  const origin = 'http://10.0.2.2:8000';
  const browser = await chromium.connectOverCDP(address.toString(), { noDefaults: true });
  try {
    const [context] = browser.contexts();
    const page = context.pages().find(target => target.url().startsWith(origin + '/'));
    assert.ok(page, 'The app WebView must be open on the isolated emulator backend.');
    assert.match(await page.evaluate(() => navigator.userAgent), /Android.+JiaheAndroid\//);
    const session = await context.newCDPSession(page);
    await session.send('Network.setCookie', { name: 'health_session', value: token, url: origin, httpOnly: true, sameSite: 'Strict' });
    await session.detach();
    await page.reload({ waitUntil: 'domcontentloaded' });
    const fixture = await page.evaluate(async () => {
      const response = await fetch('/api/v1/members/1/care');
      return response.ok && (await response.json()).followups.some(row => row.title === 'Android QA 复查');
    });
    assert.ok(fixture, 'The backend is missing the synthetic follow-up.');

    await page.getByRole('button', { name: '小康', exact: true }).last().click();
    const inbox = page.locator('.agent-inbox');
    await inbox.locator('summary').click();
    await inbox.getByRole('button', { name: '提醒设置' }).click();
    await inbox.getByRole('checkbox', { name: '复查提醒' }).check();
    await inbox.getByRole('checkbox', { name: '每周执行回顾' }).check();
    await inbox.getByRole('button', { name: '保存提醒设置' }).click();
    await inbox.getByRole('heading', { name: 'Android QA 复查' }).waitFor({ timeout: 50000 });
    const weekly = inbox.locator('article').filter({ has: page.getByRole('heading', { name: '一周执行回顾' }) });
    const approval = weekly.getByText('已保存偏好，可用于下周草稿。');
    await weekly.waitFor();
    if (!(await approval.isVisible())) {
      const propose = weekly.getByRole('button', { name: '记录提醒偏好' });
      if (await propose.isVisible()) {
        await propose.click();
        await weekly.getByLabel('偏好的提醒时间').fill('12:30');
        await weekly.getByRole('button', { name: '保存待确认偏好' }).click();
      }
      await weekly.getByRole('button', { name: '记入健康记忆' }).click();
    }
    await approval.waitFor();
    await weekly.getByRole('button', { name: '查看周报与下周草稿' }).click();
    const review = page.getByRole('region', { name: '计划周报' });
    await review.getByText('Android QA 计划', { exact: true }).waitFor();
    await review.getByRole('button', { name: /根据本周表现调整下周计划|按最新回顾重新生成草稿/ }).click();
    await review.getByText(/提醒时间参考了已确认的健康记忆.*12:30/).waitFor();
    console.log('PASS: Android WebView, real API subscription and delivery, weekly review, memory approval and draft linkage.');
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
