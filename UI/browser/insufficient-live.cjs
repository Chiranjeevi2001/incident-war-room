const { chromium } = require('playwright');
(async () => {
  const browser = await chromium.launch({executablePath:process.env.PAYLOOM_CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',headless:true});
  try {
    const page = await browser.newPage({ timezoneId:'Asia/Kolkata' });
    page.setDefaultTimeout(900000);
    await page.goto(process.env.PAYLOOM_TEST_URL);
    await page.getByLabel('Incident question').fill('Did payments fail around 05:00?');
    await page.locator('input[type=datetime-local]').fill('2026-12-15T05:00');
    await page.getByRole('button',{name:'Send'}).click();
    await page.getByRole('heading',{name:'Did payments fail around 05:00?'}).waitFor();
    for (let i=0; i<5; i++) {
      const heading = page.locator('h2').filter({hasText:'Engineer decision:'});
      const done = page.locator('p[role=status]').filter({hasText:'completed'});
      const failed = page.locator('p[role=status]').filter({hasText:/failed|recovery_required/});
      await Promise.race([heading.waitFor(),done.waitFor(),failed.waitFor()]);
      if (await failed.isVisible()) throw Error('Investigation failed before review: ' + (await failed.textContent()));
      if (await done.isVisible()) break;
      const title = await heading.textContent();
      if (title.includes('clarification')) { await page.getByLabel('Decision text').fill('15 December 2026 at 05:00 Asia/Kolkata'); await page.getByRole('button',{name:'submit',exact:true}).click(); }
      else if (title.includes('remediation_review')) await page.getByRole('button',{name:'approved',exact:true}).click();
      else if (title.includes('runbook_gap')) await page.getByRole('button',{name:'skip',exact:true}).click();
      else if (title.includes('report_review')) await page.getByRole('button',{name:'approve',exact:true}).click();
      else throw Error('Unexpected review phase');
      await heading.waitFor({state:'detached'});
    }
    await page.locator('p[role=status]').filter({hasText:'completed'}).waitFor();
    const initialTurn = page.getByRole('heading',{name:'Did payments fail around 05:00?'}).locator('..');
    const paragraphs = await initialTurn.locator('p').allTextContents();
    const initialText = paragraphs.slice(1).join(' ');
    console.log('Initial report:', initialText);
    if (!/sample/i.test(initialText) || !/insufficient|cannot|unable/i.test(initialText)) throw Error('Missing search limitation');
    if (/every payment succeeded|all payments succeeded/i.test(initialText)) throw Error('Unsupported universal success claim');
    if (!/selected source records show/i.test(initialText)) throw Error('Missing source observations');
    const citations = await page.evaluate(async () => {
      const id = localStorage.getItem('payloom.v1.selected');
      const response = await fetch(`/api/v1/investigations/${id}/turns`);
      const body = await response.json();
      return body.items[0].snapshot.report.cited_event_ids;
    });
    if (!citations?.length) throw Error('Report did not cite an original record');
    await page.getByText(/Original evidence/).click();
    const evidenceButton = page.locator('details button').filter({hasText:citations[0]});
    await evidenceButton.click();
    await page.getByRole('heading',{name:/Original source:/}).waitFor();
    await page.getByRole('button',{name:'Close source'}).click();
    await page.reload();
    await page.getByRole('heading',{name:'Did payments fail around 05:00?'}).waitFor();
    await page.getByLabel('Incident question').fill('What do the selected payment records show?');
    await page.getByRole('button',{name:'Send'}).click();
    const followupTurn=page.getByRole('heading',{name:'What do the selected payment records show?'}).locator('..');
    await followupTurn.waitFor();
    for (let i=0; i<5; i++) {
      const heading=page.locator('h2').filter({hasText:'Engineer decision:'});
      const done=followupTurn.locator('p').filter({hasText:/^completed$/});
      const failed=page.locator('p[role=status]').filter({hasText:/failed|recovery_required/});
      await Promise.race([heading.waitFor(),done.waitFor(),failed.waitFor()]);
      if (await failed.isVisible()) throw Error('Follow-up failed: '+(await failed.textContent()));
      if (await done.isVisible()) break;
      const title=await heading.textContent();
      if (title.includes('clarification')) { await page.getByLabel('Decision text').fill('15 December 2026 at 05:00 Asia/Kolkata'); await page.getByRole('button',{name:'submit',exact:true}).click(); }
      else if (title.includes('remediation_review')) { const confirmation=page.getByLabel('Runbook ID confirmation'); if (await confirmation.isVisible()) { const prompt=JSON.parse(await heading.locator('..').locator('pre').first().textContent()); await confirmation.fill(prompt.runbook.id); } await page.getByRole('button',{name:'approved',exact:true}).click(); }
      else if (title.includes('runbook_gap')) await page.getByRole('button',{name:'skip',exact:true}).click();
      else if (title.includes('report_review')) await page.getByRole('button',{name:'approve',exact:true}).click();
      else throw Error('Unexpected follow-up review phase');
      await heading.waitFor({state:'detached'});
    }
    await followupTurn.locator('p').filter({hasText:/^completed$/}).waitFor();
    const turnText=(await followupTurn.locator('p').allTextContents()).join(' ');
    console.log('Follow-up report:', turnText);
    if (!/payment|records/i.test(turnText || '')) throw Error('Follow-up did not address the payment question');
    if (/every payment succeeded|all payments succeeded/i.test(turnText)) throw Error('Follow-up made an unsupported universal success claim');
    if (!/sample/i.test(turnText)) throw Error('Follow-up did not state the search limit');
    console.log('Live browser: initial workflow, evidence, reload and payment follow-up completed');
  } finally { await browser.close(); }
})().catch(e => { console.error('Live browser failed:',e.message); process.exitCode=1; });
