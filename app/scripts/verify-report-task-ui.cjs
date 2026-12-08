// Isolated API fixtures: no user reports or external model calls are used.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const dist = path.resolve(__dirname, '../dist');
const server = http.createServer((req, res) => {
  const file = path.join(dist, req.url === '/' ? 'index.html' : req.url.split('?')[0]);
  res.setHeader('Content-Type', file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html');
  fs.createReadStream(file).on('error', () => res.end()).pipe(res);
});
const report = (id, name, status = 'done') => ({ id, name, test_name: name, mime: 'image/png', report_date: `2025-0${id % 8 + 1}-03`, ocr_status: status, subject_status: status === 'done' ? 'confirmed' : 'unverified', indicators: [] });
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 780 } });
    const errors = []; page.on('pageerror', error => errors.push(error.message));
    const reports = { 1: [report(1, '血脂检查'), report(2, '生化检查'), report(3, '待识别报告', 'queued'), report(4, '失败报告', 'failed')], 2: [report(20, '妈妈的报告')] };
    const chats = { 1: [{ id: 101, title: '报告分析', updated_at: new Date().toISOString() }], 2: [{ id: 201, title: '妈妈的对话', updated_at: new Date().toISOString() }] };
    const histories = { 101: [], 201: [] };
    const posts = [];
    const uploadPosts = [];
    const comparisons = [];
    const openedWeeks = [];
    const inboxSettings = { followups: false, reviews: false, report_changes: false, lead_days: 2, quiet_from: null, quiet_until: null };
    const featureFlags = { 'compare-reports': true, 'prepare-followup': true };
    const pollIds = [];
    const weeklyCard = { id: 71, kind: 'weekly', version: 'fixture-version', event_id: 701, week: '2026-11-23', end: '2026-11-29',
      totals: { done: 2, total: 3, blank: 1 } };
    let comparisonMessage;
    let investigationMessage;
    let investigationRequest;
    let automaticReply;
    let modelDestination = 'https://model.test/v1';
    let rejectFirstAnalysis = true;
    let nextChat = 300, nextMessage = 1000, nextReport = 5;
    await page.route('**/api/v1/**', async route => {
      const req = route.request(); const url = new URL(req.url()); const p = url.pathname;
      const member = Number(p.match(/members\/(\d+)/)?.[1] || 1);
      let data = [];
      if (p.endsWith('/me')) data = { name: '测试账号', username: 'fixture' };
      else if (p.endsWith('/catalog')) data = {};
      else if (p.endsWith('/members')) data = [1, 2].map(id => ({ id, name: id === 1 ? '爸爸' : '妈妈', relation: id === 1 ? '父亲' : '母亲', scopes: id === 1 ? ['read', 'write', 'supervise'] : ['read'], birthday: '1970-01-01' }));
      else if (p.endsWith('/assistant/status')) data = { configured: true, model: 'fixture', memory_destination: modelDestination,
        agent_features: featureFlags };
      else if (p.endsWith('/care')) data = { followups: [{ id: 41, state: 'pending', title: '血脂复查', due_date: '2027-01-12' }] };
      else if (p.endsWith('/plan-weekly')) {
        const week = url.searchParams.get('week');
        openedWeeks.push(week);
        data = { week, end: weeklyCard.end, plans: [], draft: null, totals: { total: 0, done: 0, blank: 0, scheduled: 0 },
          execution: { partial: 0, skipped: 0, recorded: 0, goal_assessed: 0, goal_met: 0 }, daily: [], categories: [], reasons: [] };
      }
      else if (/\/health-inbox(?:\/subscription)?$/.test(p)) {
        if (req.method() === 'PUT') Object.assign(inboxSettings, req.postDataJSON());
        data = { subscription: inboxSettings, permissions: { read: true, write: member === 1, supervise: member === 1 },
          cards: member === 1 ? [
            ...(inboxSettings.reviews ? [weeklyCard] : []),
            ...(inboxSettings.followups ? [{ id: 72, kind: 'followup', version: '1', followup_id: 41,
              title: '血脂到期复查', date: '2027-01-12' }] : []),
          ] : [] };
      } else if (p.endsWith('/health-inbox/cards/71/preference')) {
        const body = req.postDataJSON();
        if (req.method() === 'PUT') {
          assert.equal(body.card_version, weeklyCard.version);
          weeklyCard.preference = { state: 'pending', kind: body.kind, reminder_time: body.reminder_time, revision: 1 };
        } else {
          assert.equal(body.action, 'accept');
          weeklyCard.preference.state = 'accepted';
        }
        data = weeklyCard.preference;
      }
      else if (p.endsWith('/assistant/report-comparison') && req.method() === 'POST') {
        const body = req.postDataJSON(); comparisons.push(body);
        histories[body.conversation_id].push({ id: nextMessage++, role: 'user', content: body.question });
        const prep = body.skill === 'prepare-followup';
        const state = prep ? 'done' : 'waiting_reports';
        comparisonMessage = { id: nextMessage++, role: 'assistant', mode: 'agent_comparison', content: prep ? '准备清单已生成。' : '请选择第二份报告。',
          comparison_task: { state, destination: body.destination, report_ids: body.report_ids, skill_version: 'v1',
            skill_name: body.skill, followup_id: body.followup_id,
            trace: [{ state, steps: [{ tool: prep ? 'read_followup' : 'read_selected_reports', ok: true }] }] } };
        histories[body.conversation_id].push(comparisonMessage);
        data = comparisonMessage;
      } else if (/\/assistant\/report-comparison\/\d+\/resume$/.test(p)) {
        const body = req.postDataJSON(); comparisons.push(body);
        assert.equal(Number(p.split('/').at(-2)), comparisonMessage.id);
        comparisonMessage.content = '两份报告比较完成。';
        comparisonMessage.comparison_task.state = 'done';
        comparisonMessage.comparison_task.trace.push({ state: 'done', steps: [{ tool: 'compare_measurements', ok: true }] });
        data = comparisonMessage;
      }
      else if (/\/assistant\/report-investigation\/\d+\/resume$/.test(p)) {
        const body = req.postDataJSON();
        assert.equal(Number(p.split('/').at(-2)), investigationMessage.id);
        assert.equal(body.destination, modelDestination);
        assert.equal(body.answer, '抽血前约十天开始服用。');
        investigationRequest = body;
        investigationMessage.investigation_task.state = 'done';
        investigationMessage.investigation_task.question = null;
        investigationMessage.mode = 'model';
        investigationMessage.content = '已结合你补充的用药时间复核。';
        const messages = histories[body.conversation_id];
        const index = messages.indexOf(investigationMessage);
        const answer = { id: nextMessage++, role: 'user', content: body.answer };
        messages.splice(index, 0, answer);
        data = { messages: [answer, investigationMessage] };
      } else if (/\/assistant\/automatic-analysis\/\d+$/.test(p)) {
        assert.equal(req.postDataJSON().action, 'retry');
        return route.fulfill({ status: 409, json: { detail: { code: 'model_destination_changed', message: '解读服务已变更，请重新确认发送范围。' } } });
      }
      else if (p.endsWith('/assistant/conversations')) {
        if (req.method() === 'POST') {
          data = { id: nextChat++, title: '新对话', updated_at: new Date().toISOString() };
          chats[member].unshift(data); histories[data.id] = [];
        } else data = chats[member];
      } else if (p.endsWith('/assistant/messages')) {
        if (req.method() === 'POST') {
          const body = req.postDataJSON(); posts.push({ member, ...body });
          const ids = body.report_ids || [];
          const isPastedReport = body.model_destination && body.content.includes('参考范围') && body.content.includes('\n');
          const fallback = ids.length > 0 && rejectFirstAnalysis;
          if (fallback) rejectFirstAnalysis = false;
          let reply = `请选择要分析的报告。当前健康档案：${member === 1 ? '爸爸' : '妈妈'}。`;
          if (fallback) reply = '以下是基础 OCR 结果，完整医学解读尚未生成。\n\n' + '旧版识别明细。\n\n'.repeat(30) + '医学解读未完成：模型回答未通过数据来源核验';
          else if (ids.length) reply = '已完成所选报告的分析。';
          else if (isPastedReport) reply = '已完成粘贴报告的分析。';
          const pair = [
            { id: nextMessage++, role: 'user', content: body.content, report_ids: ids, created_at: new Date().toISOString() },
            { id: nextMessage++, role: 'assistant', content: reply, mode: fallback ? 'archive' : ids.length || isPastedReport ? 'model' : 'report_selection', report_ids: ids.length ? ids : undefined, created_at: new Date().toISOString() },
          ];
          if (ids.length === 1 && body.model_destination && body.content === '分析这份报告，优先核对用药原因') {
            assert.match(body.investigation_request_id, /^[0-9a-f-]{36}$/);
            assert.equal(body.include_health_context, true);
            investigationMessage = pair[1];
            Object.assign(investigationMessage, { mode: 'report_investigate', content: '报告提示需要核实用药时间。',
              investigation_task: { state: 'waiting_answer', destination: modelDestination,
                question: '抽血前多久开始服用这款保健品？',
                trace: [{ state: 'waiting_answer', steps: [{ tool: 'read_health_context', ok: true, count: 1 }] }] } });
          }
          if (!fallback && ids.length === 2 && body.include_report_history) {
            pair[1].report_details = {
              version: 'report-judgment-v1',
              readings: [{ id: 'ocr:1:0', name: '低密度脂蛋白胆固醇', value: 4.2, unit: 'mmol/L', reference: '0–3.4',
                status: '高于报告参考范围', origin: 'OCR 自动识别', report_id: 1 }],
              calculations: [],
            };
          }
          histories[body.conversation_id].push(...pair); data = { messages: pair };
        } else {
          data = histories[Number(url.searchParams.get('conversation_id'))] || [];
          const ids = url.searchParams.getAll('message_ids').map(Number);
          if (ids.length) {
            pollIds.push(...ids);
            data = data.filter(message => ids.includes(message.id));
          }
        }
      } else if (p.endsWith('/reports') && req.method() === 'POST') {
        const payload = req.postDataBuffer().toString('utf8');
        uploadPosts.push(payload);
        const item = report(nextReport++, '新上传报告', 'queued'); reports[member].push(item);
        const chat = Number(url.searchParams.get('conversation_id'));
        const content = payload.match(/name="content"\r\n\r\n(.*?)\r\n/)?.[1] || '';
        const automatic = url.searchParams.get('analysis') === 'auto';
        const uploadMessageId = nextMessage++;
        histories[chat].push({ id: uploadMessageId, role: 'user', content, mode: automatic ? 'report_auto_upload' : 'report_upload', report_ids: [item.id],
          attachments: [{ report_id: item.id, name: 'report.pdf', mime: 'application/pdf', url: '/fixture.pdf' }] });
        if (automatic) {
          automaticReply = { id: nextMessage++, role: 'assistant', content: '', mode: 'report_auto', report_ids: [item.id],
            analysis_upload_message_id: uploadMessageId, auto_analysis: 'recognizing', auto_analysis_note: '正在识别报告，完成后小康会自动解读。' };
          histories[chat].push(automaticReply);
        }
        data = { reports: [item] };
      } else if (/\/reports(?:\/\d+)?$/.test(p)) data = p.endsWith('/reports') ? reports[member] : reports[member].find(row => row.id === Number(p.split('/').at(-1)));
      else if (p.endsWith('/health')) data = { connected: false, daily: [] };
      await route.fulfill({ json: data });
    });
    const ask = async text => {
      await page.getByRole('textbox', { name: '向小康提问' }).fill(text);
      await page.getByRole('button', { name: '发送消息', exact: true }).click();
      await page.getByRole('form', { name: '选择分析报告' }).waitFor();
    };
    const picker = () => page.getByRole('form', { name: '选择分析报告' });
    const analyze = () => picker().getByRole('button', { name: /^分析|等待识别完成/ });
    const consent = () => page.getByRole('dialog', { name: '确认发送给 AI' });
    const sendDraft = () => page.getByRole('button', { name: '发送消息', exact: true }).click();
    const historyConsent = () => consent().getByRole('checkbox', { name: /相关历史指标/ });
    const backgroundConsent = () => consent().getByRole('checkbox', { name: /相关的目标、计划/ });
    const confirm = () => consent().getByRole('button', { name: '确认发送' }).click();
    const fresh = async () => { await page.getByRole('button', { name: '新建对话', exact: true }).click(); };
    await page.goto(`http://127.0.0.1:${server.address().port}`, { waitUntil: 'domcontentloaded' });
    const original = '分析一下我2个报告，重点说明异常';
    await ask(original);
    assert.match(await picker().innerText(), /当前健康档案：\s*爸爸/);
    assert(await picker().getByRole('checkbox', { name: /待识别报告/ }).isDisabled());
    assert(await picker().getByRole('checkbox', { name: /失败报告/ }).isDisabled());
    await picker().getByRole('checkbox', { name: /血脂检查/ }).check();
    assert(await analyze().isDisabled());
    await picker().getByRole('checkbox', { name: /生化检查/ }).check();
    assert(await analyze().isEnabled());
    const output = path.resolve(__dirname, '../.runtime/chat-ui-validation'); fs.mkdirSync(output, { recursive: true });
    for (const [width, height] of [[320, 640], [390, 780], [390, 360], [768, 800]]) {
      await page.setViewportSize({ width, height });
      await analyze().scrollIntoViewIfNeeded();
      assert(!(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)));
      const box = await analyze().boundingBox(); assert(box && box.y >= 0 && box.y + box.height <= height);
    }
    await page.setViewportSize({ width: 390, height: 780 });
    await picker().scrollIntoViewIfNeeded();
    await page.screenshot({ path: path.join(output, 'report-selection.png') });
    await analyze().click();
    assert.match(await consent().innerText(), /https:\/\/model\.test\/v1/);
    assert.equal(posts.filter(row => row.report_ids.length).length, 0);
    assert(!await historyConsent().isChecked());
    assert(!await backgroundConsent().isChecked());
    await confirm();
    const retry = page.getByRole('button', { name: '重试解读', exact: true });
    await retry.waitFor();
    const fallback = page.locator('.chat-report-failure');
    assert(await fallback.getByText('报告解读未完成', { exact: true }).isVisible());
    assert.equal(await fallback.locator('details').getAttribute('open'), null);
    await retry.click();
    await historyConsent().check();
    await backgroundConsent().check();
    await confirm();
    await page.getByText('已完成所选报告的分析。', { exact: true }).waitFor();
    assert.equal(posts.at(-1).content, original);
    assert.deepEqual(posts.at(-1).report_ids, [1, 2]);
    assert.equal(posts.at(-1).model_destination, 'https://model.test/v1');
    assert.equal(posts.at(-1).include_report_history, true);
    assert.equal(posts.at(-1).include_health_context, true);
    const answerCard = page.locator('.chat-message.assistant').last();
    const dataPanel = answerCard.locator('.analysis-readings');
    await dataPanel.getByText('全部报告读数与计算').waitFor();
    assert.equal(await dataPanel.getAttribute('open'), null);
    await dataPanel.getByText('全部报告读数与计算').click();
    await dataPanel.getByText('4.2 mmol/L', { exact: true }).waitFor();
    assert.equal(await answerCard.locator('.chat-report-source').count(), 3);

    await fresh();
    const pasted = '体检报告 项目 结果 单位 参考范围\nLDL-C 3.8 mmol/L 0–3.4\n谷丙转氨酶 48 IU/L 9–48\n请分析这份报告。';
    const composer = page.getByRole('textbox', { name: '向小康提问' });
    await composer.fill(pasted);
    await composer.press('Enter');
    await consent().getByText(/核对原件的受检者/).waitFor();
    assert.equal(await historyConsent().count(), 0);
    assert.equal(await backgroundConsent().count(), 0);
    await confirm();
    await page.getByText('已完成粘贴报告的分析。', { exact: true }).waitFor();
    assert.equal(posts.at(-1).content, pasted);
    assert.deepEqual(posts.at(-1).report_ids, []);
    assert.equal(posts.at(-1).include_report_history, false);

    // OCR and reload preserve the original task. Sending still requires a new decision.
    await fresh();
    const uploadQuestion = '分析一下我2个报告，重点比较日期';
    await ask(uploadQuestion);
    await picker().getByRole('checkbox', { name: /血脂检查/ }).check();
    await page.getByLabel('小康报告文件上传').setInputFiles({ name: 'report.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF fixture') });
    const caption = '请关注标星项';
    await page.getByRole('textbox', { name: '向小康提问' }).fill(caption);
    await page.getByText('发送后，报告原图将上传至云端识别。', { exact: true }).waitFor();
    assert.equal(uploadPosts.length, 0);
    await sendDraft();
    await picker().getByRole('status').getByText(/正在识别/).waitFor();
    assert.equal(uploadPosts.length, 1);
    assert.equal(await page.getByRole('dialog').count(), 0);
    assert.match(uploadPosts[0], /name="ocr_destination"\r\n\r\nhttps:\/\/api\.deepseek\.com/);
    assert.match(uploadPosts[0], /name="content"\r\n\r\n请关注标星项/);
    assert.equal(await page.locator('.chat-message.user').filter({ hasText: caption }).locator('.chat-document').count(), 1);
    assert(await analyze().isDisabled());
    await page.reload({ waitUntil: 'domcontentloaded' });
    await picker().getByRole('status').getByText(/正在识别/).waitFor();
    reports[1].find(row => row.id === 5).ocr_status = 'done';
    const beforeChoice = posts.length;
    await analyze().click();
    await consent().getByRole('button', { name: '取消', exact: true }).click();
    assert.equal(posts.length, beforeChoice);
    await analyze().click();
    await confirm();
    await page.getByText('已完成所选报告的分析。', { exact: true }).waitFor();
    assert.deepEqual(posts.at(-1).report_ids, [1, 5]);
    assert.equal(posts.at(-1).content, uploadQuestion);
    assert.equal(posts.filter(row => row.content === uploadQuestion && row.report_ids.length).length, 1);

    // Failed OCR stays visible, and switching member clears the pending task.
    await fresh(); await ask('分析2份报告');
    await picker().getByRole('checkbox', { name: /血脂检查/ }).check();
    await page.getByLabel('小康报告文件上传').setInputFiles({ name: 'failed.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF failed fixture') });
    await sendDraft();
    await picker().getByRole('status').getByText(/正在识别/).waitFor();
    reports[1].find(row => row.id === 6).ocr_status = 'failed';
    await picker().getByText(/识别失败，请取消该份/).waitFor();
    assert(await analyze().isDisabled());

    await fresh();
    await page.getByLabel('小康报告文件上传').setInputFiles({ name: 'automatic.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF fixture') });
    await page.getByRole('textbox', { name: '向小康提问' }).fill('这里最主要的发现是什么');
    await page.getByText('报告和问题将由云端识别、解读。', { exact: true }).waitFor();
    assert.equal(await page.getByRole('checkbox', { name: /同时发送相关目标/ }).count(), 0);
    const modelPostsBeforeAutomatic = posts.length;
    await sendDraft();
    await page.getByText('正在识别报告，完成后小康会自动解读。', { exact: true }).waitFor();
    await page.waitForResponse(response => new URL(response.url()).searchParams.getAll('message_ids').includes(String(automaticReply.id)));
    assert(pollIds.includes(automaticReply.id));
    assert.equal(await page.getByRole('dialog').count(), 0);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByText('正在识别报告，完成后小康会自动解读。', { exact: true }).waitFor();
    const attemptAt = new Date().toISOString();
    Object.assign(automaticReply, {
      content: '', auto_analysis: 'failed', auto_analysis_note: '报告解读未完成，可重试。',
      analysis_attempts: [{ id: 1, started_at: attemptAt, finished_at: attemptAt, result: 'failed', reason: 'model_destination_changed' }],
    });
    reports[1].find(row => row.id === automaticReply.report_ids[0]).ocr_status = 'done';
    modelDestination = 'https://replacement.test/v1';
    await page.getByRole('button', { name: '重试解读', exact: true }).click();
    const reconfirm = page.getByRole('dialog', { name: '确认发送给 AI' });
    await reconfirm.getByText(/replacement\.test/).waitFor();
    assert.equal(await reconfirm.getByRole('checkbox', { name: /相关历史指标/ }).count(), 0);
    assert.equal(await reconfirm.getByRole('checkbox', { name: /与问题相关的目标/ }).count(), 0);
    assert.equal(posts.length, modelPostsBeforeAutomatic);
    assert.doesNotMatch(uploadPosts.at(-1), /name="include_health_context"/);
    await reconfirm.getByRole('button', { name: '确认发送', exact: true }).click();
    await page.getByText('已完成所选报告的分析。', { exact: true }).waitFor();
    assert.equal(posts.at(-1).model_destination, modelDestination);
    assert.equal(posts.at(-1).content, '这里最主要的发现是什么');
    assert.equal(posts.at(-1).include_health_context, false);
    Object.assign(automaticReply, {
      content: '主要发现已经生成。', mode: 'model', auto_analysis: undefined, auto_analysis_note: undefined,
      analysis_attempts: [{ id: 2, started_at: attemptAt, generating_at: attemptAt, checking_at: attemptAt, finished_at: attemptAt, result: 'done' }],
    });
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByText('主要发现已经生成。', { exact: true }).waitFor();
    await page.getByText('解读过程', { exact: true }).click();
    await page.getByText(/核对依据.*已完成/).waitFor();
    assert.equal(await page.getByRole('button', { name: '让小康回答', exact: true }).count(), 0);

    await page.getByRole('button', { name: '比较两份报告', exact: true }).click();
    const agent = page.getByRole('dialog', { name: '报告比较任务' });
    await agent.getByRole('checkbox').first().check();
    await agent.getByRole('button', { name: '确认发送并创建任务' }).click();
    await page.getByText('请选择第二份报告。', { exact: true }).waitFor();
    assert.equal(comparisons[0].report_ids.length, 1);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: '选择报告并继续' }).click();
    assert(await agent.getByRole('checkbox').first().isChecked());
    assert(await agent.getByRole('button', { name: '确认发送并继续' }).isDisabled());
    await agent.getByRole('checkbox').nth(1).check();
    await agent.getByRole('button', { name: '确认发送并继续' }).click();
    await page.getByText('两份报告比较完成。', { exact: true }).waitFor();
    await page.getByText('报告比较过程 · v1', { exact: true }).click();
    await page.getByText('对照指标', { exact: true }).waitFor();
    assert.equal(comparisons[1].report_ids.length, 2);

    await page.getByRole('button', { name: '准备复查', exact: true }).click();
    const prep = page.getByRole('dialog', { name: '复查准备任务' });
    await prep.getByLabel('关联已登记复查').selectOption('41');
    await prep.getByRole('button', { name: '确认发送并创建任务' }).click();
    await page.getByText('准备清单已生成。', { exact: true }).waitFor();
    assert.equal(comparisons[2].skill, 'prepare-followup');
    assert.equal(comparisons[2].followup_id, 41);
    await page.getByText('复查准备过程 · v1', { exact: true }).click();
    await page.getByText('核对已选复查安排', { exact: true }).waitFor();

    await page.getByText('健康任务', { exact: true }).click();
    await page.getByRole('button', { name: '提醒设置', exact: true }).click();
    await page.getByRole('checkbox', { name: '复查提醒', exact: true }).check();
    await page.getByRole('checkbox', { name: '每周执行回顾', exact: true }).check();
    await page.getByRole('button', { name: '保存提醒设置', exact: true }).click();
    await page.getByRole('heading', { name: '血脂到期复查', exact: true }).waitFor();
    await page.getByRole('button', { name: '准备这次复查', exact: true }).click();
    assert.equal(await prep.getByLabel('关联已登记复查').inputValue(), '41');
    await prep.getByRole('button', { name: '取消', exact: true }).click();
    assert.equal(comparisons.length, 3);
    await page.getByRole('button', { name: '记录提醒偏好', exact: true }).click();
    await page.getByLabel('偏好的提醒时间').fill('12:30');
    await page.getByRole('button', { name: '保存待确认偏好', exact: true }).click();
    await page.getByText(/待确认偏好.*12:30/).waitFor();
    await page.getByRole('button', { name: '记入健康记忆', exact: true }).click();
    await page.getByText('已保存偏好，可用于下周草稿。', { exact: true }).waitFor();
    await page.getByRole('button', { name: '查看周报与下周草稿', exact: true }).click();
    await page.getByRole('region', { name: '计划周报' }).getByText('2026-11-23 至 2026-11-29', { exact: true }).waitFor();
    assert.equal(openedWeeks.at(-1), '2026-11-23');
    await page.getByRole('button', { name: '小康', exact: true }).last().click();
    featureFlags['compare-reports'] = false;
    featureFlags['prepare-followup'] = false;
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.getByText('准备清单已生成。', { exact: true }).waitFor();
    assert.equal(await page.getByRole('button', { name: '比较两份报告', exact: true }).count(), 0);
    assert.equal(await page.getByRole('button', { name: '准备复查', exact: true }).count(), 0);

    await ask('分析这份报告，优先核对用药原因');
    await picker().getByRole('checkbox', { name: /血脂检查/ }).check();
    await analyze().click();
    await backgroundConsent().check();
    await confirm();
    const clarification = page.getByLabel('抽血前多久开始服用这款保健品？');
    await clarification.waitFor();
    await page.reload({ waitUntil: 'domcontentloaded' });
    await clarification.fill('抽血前约十天开始服用。');
    await page.getByRole('button', { name: '提交并继续分析', exact: true }).click();
    await page.getByText('已结合你补充的用药时间复核。', { exact: true }).waitFor();
    assert.ok(investigationRequest);
    assert.equal(await clarification.count(), 0);

    const callsBeforeSwitch = posts.length;
    await page.getByRole('button', { name: '切换当前成员' }).click();
    await page.getByRole('button', { name: '切换到妈妈', exact: true }).click();
    await page.getByText('一起看看妈妈的健康近况吧。', { exact: false }).waitFor();
    assert.equal(await picker().count(), 0);
    assert.equal(posts.length, callsBeforeSwitch);
    await ask('分析报告');
    assert.equal(await picker().getByRole('button', { name: '上传报告', exact: true }).count(), 0);
    assert.equal(await picker().getByRole('checkbox').count(), 1);
    assert.deepEqual(errors, []);
    console.log('PASS: report tasks, P2 clarification and reload, Agent comparison and follow-up, health subscriptions and preference confirmation, member isolation and four viewport sizes.');
  } finally { await browser.close(); server.close(); }
})().catch(error => { console.error(error); server.close(); process.exitCode = 1; });
