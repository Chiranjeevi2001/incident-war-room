const { test } = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

test('workspace creates, restores, follows up and reviews a high-risk proposal', async () => {
  const server = http.createServer((req, res) => {
    const file = req.url === '/' ? 'v1.html' : path.basename(req.url.split('?')[0]);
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
    let status='completed', action=null, revision=1;
    let turns=[{turn_id:'t1',sequence:1,status:'completed',question:'Why did payments fail?',snapshot:{report:{text:'Fixture finding.'},coverage:{status:'complete'}}}];
    const sent=[];
    await page.route('**/api/v1/**', async route => {
      const req=route.request(), url=new URL(req.url()), endpoint=url.pathname.replace('/api/v1/','');
      const send = body => route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(body)});
      if (endpoint === 'investigation-config') return send({dataset_id:'D',services:['payments-svc'],environment:'demo'});
      if (endpoint === 'investigations' && req.method() === 'POST') { sent.push(req.postDataJSON()); return send({investigation_id:'i'}); }
      if (endpoint === 'investigations') return send({items:[{investigation_id:'i',status}]});
      if (endpoint.endsWith('/events')) return route.fulfill({status:200,contentType:'text/event-stream',body:': heartbeat\n\n'});
      if (endpoint.endsWith('/evidence/E1')) return send({item:{event_id:'E1',service:'payments-svc',message:'Original source record'}});
      if (endpoint.endsWith('/evidence')) return send({items:[{event_id:'E1',service:'payments-svc'}]});
      if (endpoint.endsWith('/turns') && req.method() === 'POST') {
        const body=req.postDataJSON(); sent.push(body);
        turns.push({turn_id:'t2',sequence:2,status:'awaiting_remediation_review',question:body.question,snapshot:{coverage:{status:'complete'}}});
        status='awaiting_remediation_review'; action={type:'remediation_review',proposal_id:'p',runbook:{id:'RB-15',risk:'high'}}; revision++;
        return send({investigation_id:'i'});
      }
      if (endpoint.endsWith('/turns')) return send({items:turns});
      if (endpoint.endsWith('/remediation-reviews')) { sent.push(req.postDataJSON()); status='completed'; action=null; turns[1].status='completed'; turns[1].snapshot.report={text:'The selected ledger records are insufficient to establish missing entries.'}; return send({investigation_id:'i'}); }
      if (['clarifications','solutions','runbook-publications','report-reviews','report-confirmations'].some(name => endpoint.endsWith('/'+name))) {
        sent.push(req.postDataJSON()); status='completed'; action=null; return send({investigation_id:'i'});
      }
      if (endpoint === 'investigations/i') return send({investigation_id:'i',status,revision,current_action:action});
      return route.fulfill({status:404,body:'{}'});
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.getByLabel('Incident question').fill('Why did payments fail?');
    await page.getByRole('button',{name:'Send'}).click();
    await page.getByText('Fixture finding.').waitFor();
    await page.getByText('Original evidence (1)').click();
    await page.getByRole('button',{name:'E1 · payments-svc'}).click();
    await page.getByText('Original source record').waitFor();
    await page.getByRole('button',{name:'Close source'}).click();
    await page.reload();
    await page.getByText('Fixture finding.').waitFor();
    await page.getByLabel('Incident question').fill('Did the ledger miss entries?');
    await page.getByRole('button',{name:'Send'}).click();
    await page.getByLabel('Runbook ID confirmation').fill('RB-15');
    await page.getByRole('button',{name:'approved',exact:true}).click();
    await page.waitForFunction(() => document.body.textContent.includes('completed'));
    await page.getByText('The selected ledger records are insufficient to establish missing entries.').waitFor();
    assert.equal(sent[1].question,'Did the ledger miss entries?');
    assert.equal(sent[2].confirmation_runbook_id,'RB-15');
    const cases = [
      [{type:'clarification',question:'When?'}, 'submit', 'A timestamp', 'response'],
      [{type:'runbook_gap',message:'Provide a solution'}, 'provide', 'Procedure', 'text'],
      [{type:'runbook_publication',runbook_id:'R',procedure:'Procedure'}, 'approve', '', 'decision'],
      [{type:'report_review',report_id:'r',report:{text:'Draft'}}, 'edit and approve', 'Edited report', 'edited_text'],
      [{type:'confirm_report_edit',report_id:'r',warning:'Review change'}, 'confirm', '', 'decision'],
    ];
    for (const [prompt, choice, text, field] of cases) {
      action = prompt; status = 'awaiting_review'; revision++;
      await page.reload();
      await page.getByRole('heading',{name:`Engineer decision: ${prompt.type}`}).waitFor();
      if (text) await page.getByLabel('Decision text').fill(text);
      await page.getByRole('button',{name:choice,exact:true}).click();
      await page.waitForFunction(() => !document.body.textContent.includes('Engineer decision:'));
      assert.equal(sent.at(-1)[field], text || choice);
    }
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
});
