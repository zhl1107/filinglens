// Real browser: production panel functions, controlled responses, then live Nasdaq API.
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { Browser } from './cdp.mjs';

const root = new URL('../../', import.meta.url);
const html = fs.readFileSync(new URL('templates/index.html', root), 'utf8').replace(/\r\n/g, '\n');
function extract(name) {
  const m = html.match(new RegExp(`(?:async )?function ${name}\\([^]*?\\n}\\n`));
  assert.ok(m, name);
  return m[0];
}
const styles = html.match(/<style>([^]*?)<\/style>/)[1];
const functions = ['esc', 'renderNextEarnings', 'loadNextEarnings'].map(extract).join('\n');
const b = await Browser.launch({ width: 1200, height: 700 });
try {
  // Same origin without starting unrelated charts, quotes or SEC analysis.
  await b.goto('http://127.0.0.1:5173/__earnings_panel_test__');
  const tree = await b.send('Page.getFrameTree');
  await b.send('Page.setDocumentContent', { frameId: tree.frameTree.frame.id, html: `<!doctype html><html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><style>${styles}</style><body><main class="wrap"><div class="card"><h1>AXTI · AXT Inc</h1><div class="next-earnings" id="next-earnings"></div></div></main></body></html>` });
  await b.send('Runtime.evaluate', { expression: `window.panelNativeFetch=window.fetch.bind(window);const $=id=>document.getElementById(id);let SEQ=1,NEXT_EARN_ABORT=null;${functions}` });
  const found = { ok: true, data: { next: { date: '2026-10-29', weekday: '四', when: '盘后' }, calendar_complete: true } };
  await b.evaluate(`(() => { renderNextEarnings(${JSON.stringify(found)}); return true; })()`);
  assert.match(await b.evaluate(`$('next-earnings').innerText`), /2026-10-29.*美股盘后/);
  assert.match(await b.evaluate(`$('next-earnings').innerText`), /日期按美东/);
  await b.evaluate(`(() => { renderNextEarnings({ok:true,data:{next:null},text:'暂未查到预告'}); return true; })()`);
  assert.match(await b.evaluate(`$('next-earnings').innerText`), /暂未查到预告日期/);
  await b.evaluate(`(() => { renderNextEarnings({ok:false,text:'来源失败'}); $('next-earnings').dataset.ticker='AXTI'; window.calls=[];window.fetch=async url=>{calls.push(url);return {json:async()=>(${JSON.stringify(found)})}}; $('next-earnings-retry').click(); return true; })()`);
  await b.waitFor(`$('next-earnings').innerText.includes('2026-10-29')`);
  assert.match(await b.evaluate('calls[0]'), /ticker=AXTI/);
  // Old stock's late response must not overwrite the newly selected stock.
  await b.evaluate(`(() => { window.fetch=url=>new Promise(resolve=>{window.resolveOld=()=>resolve({json:async()=>(${JSON.stringify(found)})});});loadNextEarnings('AXTI',SEQ);++SEQ;renderNextEarnings({ok:true,data:{next:{date:'2026-11-05',weekday:'四',when:'盘前'}}});resolveOld();return true; })()`);
  await b.waitFor(`$('next-earnings').innerText.includes('2026-11-05')`);
  assert.doesNotMatch(await b.evaluate(`$('next-earnings').innerText`), /2026-10-29/);
  // Restore browser fetch and verify the actual newly added route/source.
  const live = await b.evaluate(`(async()=>{window.fetch=window.panelNativeFetch;return await (await fetch('/api/earnings/next?ticker=AXTI')).json()})()`);
  assert.equal(live.ok, true);
  assert.equal(live.data.next.date, '2026-10-29');
  await b.evaluate(`(() => {renderNextEarnings(${JSON.stringify(live)});return true;})()`);
  await b.screenshot(new URL('tools/uicheck/shots/next-earnings-live.png', root).pathname.replace(/^\/(\w:)/, '$1'));
  await b.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  assert.equal(await b.evaluate('document.documentElement.scrollWidth <= innerWidth'), true);
  await b.screenshot(new URL('tools/uicheck/shots/next-earnings-mobile.png', root).pathname.replace(/^\/(\w:)/, '$1'));
  // Finally verify real full-page integration, not only the isolated renderer.
  await b.send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });
  await b.goto('http://127.0.0.1:5173/');
  await b.evaluate(`(() => {$('ticker').value='AXTI';$('go').click();return true;})()`);
  await b.waitFor(`$('cur-target').innerText.includes('AXTI') && $('next-earnings').dataset.ticker === 'AXTI' && $('next-earnings').innerText.includes('2026-10-29')`, { timeoutMs: 25000 });
  assert.equal(await b.evaluate(`getComputedStyle($('next-earnings')).display`), 'flex');
  await b.evaluate(`(() => {document.querySelector('.co-head').scrollIntoView();return true;})()`);
  await b.screenshot(new URL('tools/uicheck/shots/next-earnings-integrated.png', root).pathname.replace(/^\/(\w:)/, '$1'));
  console.log(JSON.stringify({ checks: 7, live_next: live.data.next, mobile_overflow: false, full_page: true }));
} finally { await b.close(); }
