const { test } = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

test('workspace creates, restores, follows up and reviews a high-risk proposal', async () => {
  const server = http.createServer((req, res) => {
    if (req.url.startsWith('/api/v1/') && req.url.includes('/report.pdf')) {
      res.writeHead(200, {'Content-Type':'application/pdf','Content-Disposition':'attachment; filename="incident.pdf"'});
      res.end('%PDF-1.4\nfixture');
      return;
    }
    const pathname = req.url.split('?')[0];
    const file = pathname === '/' ? 'v1.html' : path.basename(pathname);
    const name = path.join(__dirname, '..', 'dist', file);
    if (!fs.existsSync(name)) { res.writeHead(404); res.end(); return; }
    res.setHeader('Content-Type', file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html');
    fs.createReadStream(name).pipe(res);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({executablePath:process.env.PAYLOOM_CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless:true});
    const page = await browser.newPage();
    await page.addInitScript(() => {
      class FixtureEventSource {
        constructor() { this.listeners = {}; window.fixtureEvents = this; setTimeout(() => this.onopen?.(), 0); }
        addEventListener(name, listener) { this.listeners[name] = listener; }
        close() {}
        stage() { this.listeners.stage?.({data:JSON.stringify({stage:'analyst',message:'Analyzing evidence'})}); }
      }
      window.EventSource = FixtureEventSource;
    });
    const investigationId = '62e0c233-d2d9-4c2d-a93e-796f2a3629ed';
    let status='completed', action=null, revision=1;
    let turns=[{turn_id:'t1',sequence:1,status:'completed',question:'Why did payments fail?',snapshot:{report:{text:'Fixture finding.',cited_event_ids:['E1']},coverage:{status:'complete'}}}];
    const sent=[], createKeys=[], reads=[];
    let failValidationOnce=true;
    let releaseSource, releaseReview;
    await page.route('**/api/v1/**', async route => {
      const req=route.request(), url=new URL(req.url()), endpoint=url.pathname.replace('/api/v1/','');
      if(req.method()==='GET') reads.push(endpoint);
      const send = body => route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(body)});
      if (endpoint === 'investigation-config') return send({dataset_id:'D',services:['payments-svc'],environment:'demo'});
      if (endpoint === 'monitoring/recent') return send({configured:true,runs:[
        {id:'mon1',started_at:'2026-12-15T02:05:00Z',kind:'resume',status:'completed',duration_ms:1600,
          stages:[{name:'scribe',label:'Report drafting',status:'completed',duration_ms:1200}]},
        {id:'mon2',started_at:'2026-12-15T02:02:00Z',kind:'investigation',status:'failed',duration_ms:730,
          stages:[{name:'retrieve',label:'Evidence retrieval',status:'failed',duration_ms:680}]},
      ]});
      if (endpoint === 'investigations' && req.method() === 'POST') {
        createKeys.push(req.headers()['idempotency-key']);
        if (failValidationOnce) {
          failValidationOnce=false;
          return route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({error:{message:'OCI session authentication failed. Your text was not submitted. Refresh the OCI session and try again.'}})});
        }
        sent.push(req.postDataJSON()); return send({investigation_id:investigationId});
      }
      if (endpoint === 'investigations') return send({items:[{investigation_id:investigationId,question:'Why did payments fail?',status,report:turns[turns.length-1].snapshot.report}]});
      if (endpoint.endsWith('/report.pdf')) return route.continue();
      if (endpoint.endsWith('/events')) return route.fulfill({status:200,contentType:'text/event-stream',body:': heartbeat\n\n'});
      if (endpoint.endsWith('/evidence/E1')) {
        await new Promise(resolve=>{releaseSource=resolve});
        return send({item:{event_id:'E1',service:'payments-svc',message:'Original source record'}});
      }
      if (endpoint.endsWith('/evidence')) return url.searchParams.has('cursor')
        ? send({items:[{event_id:'E2',service:'ledger-svc',message:'Additional source event',level:'INFO',timestamp:'2026-12-15T02:01:00Z'}],next_cursor:null})
        : send({items:[{event_id:'E1',service:'payments-svc',message:'Selected payment event',level:'ERROR',timestamp:'2026-12-15T02:00:00Z'}],next_cursor:'1'});
      if (endpoint.endsWith('/turns') && req.method() === 'POST') {
        const body=req.postDataJSON(); sent.push(body);
        turns.push({turn_id:'t2',sequence:2,status:'awaiting_remediation_review',question:body.question,snapshot:{coverage:{status:'complete'}}});
        status='awaiting_remediation_review'; action={type:'remediation_review',proposal_id:'p',runbook:{id:'RB-15',risk:'high'}}; revision++;
        return send({investigation_id:investigationId});
      }
      if (endpoint.endsWith('/turns')) return send({items:turns});
      if (endpoint.endsWith('/remediation-reviews')) { sent.push(req.postDataJSON()); await new Promise(resolve=>{releaseReview=resolve}); status='completed'; action=null; turns[1].status='completed'; turns[1].snapshot.report={text:'The selected ledger records are insufficient to establish missing entries.'}; return send({investigation_id:investigationId}); }
      if (['clarifications','solutions','runbook-publications','report-reviews','report-confirmations','followup-decisions'].some(name => endpoint.endsWith('/'+name))) {
        assert.equal(endpoint.split('/')[1], investigationId);
        sent.push(req.postDataJSON()); status='completed'; action=null; return send({investigation_id:investigationId});
      }
      if (endpoint === `investigations/${investigationId}`) return send({investigation_id:investigationId,question:'Why did payments fail?',status,revision,current_action:action,report:turns[turns.length-1].snapshot.report});
      return route.fulfill({status:404,body:'{}'});
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.getByRole('button',{name:'Monitoring',exact:true}).click();
    const monitor = page.getByRole('dialog',{name:'Monitoring'});
    await monitor.getByText('Report drafting').waitFor();
    await monitor.getByRole('button',{name:'Failures only'}).click();
    await monitor.getByText('Evidence retrieval').waitFor();
    assert.equal(await monitor.getByText('680 ms',{exact:true}).isVisible(),true);
    const monitoringReload = page.waitForRequest(req => req.url().includes('/monitoring/recent?hours=168'));
    await monitor.getByLabel('Monitoring time range').selectOption('168');
    await monitoringReload;
    await monitor.getByText('Evidence retrieval').waitFor();
    await monitor.getByRole('button',{name:'Close',exact:true}).click();
    await page.getByLabel('Incident question').fill('Why did payments fail?');
    await page.getByRole('button',{name:'Send'}).click();
    await page.getByRole('alert').getByText(/OCI session authentication failed/).waitFor();
    assert.equal(await page.getByLabel('Incident question').inputValue(),'Why did payments fail?');
    await page.getByRole('button',{name:'Send'}).click();
    await page.getByText('Fixture finding.').waitFor();
    assert.equal(createKeys[0],createKeys[1]);
    await page.waitForTimeout(900);
    const beforeStage=reads.length;
    await page.evaluate(() => window.fixtureEvents.stage());
    await page.waitForTimeout(500);
    assert.equal(reads.length,beforeStage,'A progress stage should not reload investigation data');
    await page.getByRole('button',{name:'Report',exact:true}).click();
    await page.getByRole('heading',{name:'Investigation report'}).waitFor();
    const download = page.getByRole('link',{name:'Download PDF'});
    await download.waitFor();
    assert.match(await download.getAttribute('href'), /report\.pdf\?turn_id=t1$/);
    const downloaded=page.waitForEvent('download');
    const postsBeforeDownload=sent.length;
    await download.click();
    const saved=await downloaded;
    assert.equal(sent.length,postsBeforeDownload);
    assert.match(saved.suggestedFilename(),/\.pdf$/i);
    assert.equal(fs.readFileSync(await saved.path()).subarray(0,4).toString(),'%PDF');
    await page.getByRole('button',{name:'Close',exact:true}).click();
    await page.getByRole('button',{name:'Search chats'}).click();
    await page.getByLabel('Find a conversation').fill('payments');
    await page.getByRole('dialog').getByRole('button',{name:/Why did payments fail/}).click();
    await page.getByRole('button',{name:/All logs/}).click();
    await page.getByText('Selected payment event').waitFor();
    await page.getByRole('button',{name:'Load more source records'}).click();
    await page.getByText('Additional source event').waitFor();
    await page.getByRole('button',{name:'Request trace'}).click();
    await page.getByText('No cross-service trace is available in the selected records.').waitFor();
    await page.getByRole('button',{name:'Timeline',exact:true}).click();
    if (process.env.PAYLOOM_BROWSER_SCREENSHOT) await page.screenshot({path:process.env.PAYLOOM_BROWSER_SCREENSHOT});
    await page.getByRole('button',{name:'Source 1'}).click();
    await page.getByRole('dialog').getByText('Loading original record…').waitFor();
    assert.equal(await page.getByRole('dialog').getByText('Selected payment event').isVisible(),true);
    assert.equal(typeof releaseSource,'function');
    releaseSource();
    await page.getByText('Original source record').waitFor();
    await page.getByRole('button',{name:'Close source'}).click();
    await page.reload();
    await page.getByText('Fixture finding.').waitFor();
    await page.getByLabel('Incident question').fill('Did the ledger miss entries?');
    await page.getByRole('button',{name:'Send'}).click();
    assert.equal(await page.getByRole('button',{name:'Approve',exact:true}).isDisabled(),true);
    await page.getByLabel('Runbook ID confirmation').fill('RB-15');
    await page.getByRole('button',{name:'Approve',exact:true}).click();
    await page.getByRole('button',{name:'Submitting…'}).waitFor();
    assert.equal(await page.getByRole('button',{name:'Submitting…'}).getAttribute('aria-busy'),'true');
    assert.equal(typeof releaseReview,'function');
    releaseReview();
    await page.waitForFunction(() => document.body.textContent.includes('completed'));
    await page.getByText('The selected ledger records are insufficient to establish missing entries.').waitFor();
    assert.equal(sent[1].question,'Did the ledger miss entries?');
    assert.equal(sent[2].confirmation_runbook_id,'RB-15');
    await page.evaluate(() => localStorage.setItem('payloom.v1.selected', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'));
    await page.goto(`http://127.0.0.1:${server.address().port}/?investigation=${investigationId}`);
    await page.getByText('The selected ledger records are insufficient to establish missing entries.').waitFor();
    const cases = [
      [{type:'followup_consent',question:'Run another investigation?'}, 'Yes', 'yes', 'decision', 'Investigate further?'],
      [{type:'followup_consent',question:'Run another investigation?'}, 'No', 'no', 'decision', 'Investigate further?'],
      [{type:'clarification',question:'When?'}, 'Submit', 'A timestamp', 'response', 'More detail needed'],
      [{type:'runbook_gap',message:'Provide a solution'}, 'Submit solution', 'Procedure', 'text', 'No matching runbook found'],
      [{type:'runbook_publication',runbook_id:'R',procedure:'Procedure'}, 'Approve', 'approve', 'decision', 'Publish proposed runbook?'],
      [{type:'report_review',report_id:'r',report:{text:'Draft'}}, 'Edit and approve', 'Edited report', 'edited_text', 'Review the report'],
      [{type:'confirm_report_edit',report_id:'r',warning:'Review change'}, 'Confirm', 'confirm', 'decision', 'Confirm report edit'],
    ];
    for (const [prompt, choice, text, field, heading] of cases) {
      action = prompt; status = 'awaiting_review'; revision++;
      await page.reload();
      await page.getByRole('heading',{name:heading}).waitFor();
      if (text && field !== 'decision') await page.getByLabel('Decision text').fill(text);
      await page.getByRole('button',{name:choice,exact:true}).click();
      await page.getByRole('heading',{name:heading}).waitFor({state:'detached'});
      assert.equal(sent.at(-1)[field], text || choice);
    }
    await page.setViewportSize({width:390,height:844});
    await page.getByRole('button',{name:'Open sidebar'}).click();
    await page.getByRole('button',{name:'New chat'}).click();
    await page.getByRole('heading',{name:'What are we investigating?'}).waitFor();
    assert.equal(new URL(page.url()).searchParams.has('investigation'), false);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);
    await page.getByRole('button',{name:'Switch to dark mode'}).last().click();
    assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
