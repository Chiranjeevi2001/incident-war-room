const { chromium } = require('playwright');
(async () => {
  const browser = await chromium.launch({executablePath:process.env.PAYLOOM_CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',headless:true});
  try {
    const page = await browser.newPage({ timezoneId:'Asia/Kolkata' });
    page.setDefaultTimeout(900000);
    await page.goto(process.env.PAYLOOM_TEST_URL);
    await page.getByLabel('Incident question').fill('Why did payments fail?');
    await page.locator('input[type=datetime-local]').fill('2026-12-15T02:00');
    await page.getByRole('button',{name:'Send'}).click();
    await page.getByRole('heading',{name:'Why did payments fail?'}).waitFor();
    for (let i=0; i<5; i++) {
      const heading = page.locator('h2').filter({hasText:'Engineer decision:'});
      const done = page.locator('p[role=status]').filter({hasText:'completed'});
      const failed = page.locator('p[role=status]').filter({hasText:/failed|recovery_required/});
      await Promise.race([heading.waitFor(),done.waitFor(),failed.waitFor()]);
      if (await failed.isVisible()) throw Error('Investigation failed before review: ' + (await failed.textContent()));
      if (await done.isVisible()) break;
      const title = await heading.textContent();
      if (title.includes('clarification')) { await page.getByLabel('Decision text').fill('15 December 2026 at 02:00 Asia/Kolkata'); await page.getByRole('button',{name:'submit',exact:true}).click(); }
      else if (title.includes('remediation_review')) await page.getByRole('button',{name:'approved',exact:true}).click();
      else if (title.includes('runbook_gap')) await page.getByRole('button',{name:'skip',exact:true}).click();
      else if (title.includes('report_review')) await page.getByRole('button',{name:'approve',exact:true}).click();
      else throw Error('Unexpected review phase');
      await heading.waitFor({state:'detached'});
    }
    await page.locator('p[role=status]').filter({hasText:'completed'}).waitFor();
    await page.getByText(/Original evidence/).click();
    const evidenceButton = page.locator('details button').first();
    await evidenceButton.click();
    await page.getByRole('heading',{name:/Original source:/}).waitFor();
    await page.getByRole('button',{name:'Close source'}).click();
    await page.reload();
    await page.getByRole('heading',{name:'Why did payments fail?'}).waitFor();
    await page.getByLabel('Incident question').fill('Did the ledger miss entries?');
    await page.getByRole('button',{name:'Send'}).click();
    const followupTurn=page.getByRole('heading',{name:'Did the ledger miss entries?'}).locator('..');
    await followupTurn.waitFor();
    for (let i=0; i<5; i++) {
      const heading=page.locator('h2').filter({hasText:'Engineer decision:'});
      const done=followupTurn.locator('p').filter({hasText:/^completed$/});
      const failed=page.locator('p[role=status]').filter({hasText:/failed|recovery_required/});
      await Promise.race([heading.waitFor(),done.waitFor(),failed.waitFor()]);
      if (await failed.isVisible()) throw Error('Follow-up failed: '+(await failed.textContent()));
      if (await done.isVisible()) break;
      const title=await heading.textContent();
      if (title.includes('clarification')) { await page.getByLabel('Decision text').fill('15 December 2026 at 02:00 Asia/Kolkata'); await page.getByRole('button',{name:'submit',exact:true}).click(); }
      else if (title.includes('remediation_review')) { const confirmation=page.getByLabel('Runbook ID confirmation'); if (await confirmation.isVisible()) { const prompt=JSON.parse(await heading.locator('..').locator('pre').first().textContent()); await confirmation.fill(prompt.runbook.id); } await page.getByRole('button',{name:'approved',exact:true}).click(); }
      else if (title.includes('runbook_gap')) await page.getByRole('button',{name:'skip',exact:true}).click();
      else if (title.includes('report_review')) await page.getByRole('button',{name:'approve',exact:true}).click();
      else throw Error('Unexpected follow-up review phase');
      await heading.waitFor({state:'detached'});
    }
    await followupTurn.locator('p').filter({hasText:/^completed$/}).waitFor();
    const turnText=(await followupTurn.locator('p').allTextContents()).join(' ');
    if (!/ledger|entries/i.test(turnText || '')) throw Error('Follow-up did not address the ledger question');
    console.log('Live browser: initial workflow, evidence, reload and ledger follow-up completed');
  } finally { await browser.close(); }
})().catch(e => { console.error('Live browser failed:',e.message); process.exitCode=1; });
