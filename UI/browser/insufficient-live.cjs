const { chromium } = require('playwright');
(async () => {
  const browser = await chromium.launch({executablePath:process.env.PAYLOOM_CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',headless:true});
  try {
    const page = await browser.newPage({ timezoneId:'Asia/Kolkata' });
    page.setDefaultTimeout(900000);
    await page.goto(process.env.PAYLOOM_TEST_URL);
    await page.getByLabel('Incident question').fill('Did payments fail around 05:00?');
    await page.getByText('Time and service').click();
    await page.locator('input[type=datetime-local]').fill('2026-12-15T05:00');
    await page.getByRole('button',{name:'Send',exact:true}).click();
    async function completeReview(turnHeading) {
      for (let i=0;i<6;i++) {
        const card=page.locator('.review-card');
        const done=turnHeading.locator('..').locator('.lineTop small').filter({hasText:'completed'});
        const failed=page.locator('.status-error');
        await Promise.race([card.waitFor(),done.waitFor(),failed.waitFor()]);
        if(await failed.isVisible()) throw Error('Investigation failed: '+await failed.textContent());
        if(await done.isVisible()) return;
        const title=await card.locator('h2').textContent();
        if(title==='More detail needed'){await card.getByLabel('Decision text').fill('15 December 2026 at 05:00 Asia/Kolkata');await card.getByRole('button',{name:'Submit',exact:true}).click()}
        else if(title==='Review suggested runbook'){if(await card.getByLabel('Runbook ID confirmation').isVisible())throw Error('High-risk runbook requires human review');await card.getByRole('button',{name:'Reject',exact:true}).click()}
        else if(title==='No matching runbook found')await card.getByRole('button',{name:'Skip',exact:true}).click();
        else if(title==='Review the report')await card.getByRole('button',{name:'Approve report',exact:true}).click();
        else throw Error('Unexpected review phase: '+title);
        await card.waitFor({state:'detached'});
      }
      throw Error('Review did not complete');
    }
    const initial=page.getByRole('heading',{name:'Did payments fail around 05:00?'});
    await initial.waitFor();await completeReview(initial);
    const initialTurn=initial.locator('..'), initialText=await initialTurn.locator('.answer-text').textContent();
    console.log('Initial report:',initialText);
    if(!/sample/i.test(initialText)||!/insufficient|cannot|unable/i.test(initialText))throw Error('Missing search limitation');
    if(/every payment succeeded|all payments succeeded/i.test(initialText))throw Error('Unsupported universal success claim');
    if(!/selected source records show/i.test(initialText))throw Error('Missing source observations');
    await initialTurn.getByRole('button',{name:'Source 1'}).click();
    await page.getByRole('heading',{name:'Original source'}).waitFor();
    await page.getByRole('button',{name:'Close source'}).click();
    await page.reload();await page.getByRole('heading',{name:'Did payments fail around 05:00?'}).waitFor();
    await page.getByLabel('Incident question').fill('What do the selected payment records show?');
    await page.getByRole('button',{name:'Send',exact:true}).click();
    const follow=page.getByRole('heading',{name:'What do the selected payment records show?'});
    await follow.waitFor();await completeReview(follow);
    const followText=await follow.locator('..').locator('.answer-text').textContent();
    console.log('Follow-up report:',followText);
    if(!/payment|records/i.test(followText)||!/sample/i.test(followText)||/every payment succeeded|all payments succeeded/i.test(followText))throw Error('Unsafe or irrelevant follow-up');
    console.log('Live browser: prototype workspace, source, reload and payment follow-up completed');
  } finally { await browser.close(); }
})().catch(e=>{console.error('Live browser failed:',e.message);process.exitCode=1});
