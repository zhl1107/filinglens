/** Run against the offline RMB fixture server; checks actual calculation responses and rendering. */
import assert from 'node:assert/strict';
import { Browser } from './cdp.mjs';

const base = process.argv[2] || 'http://127.0.0.1:5189';
const browser = await Browser.launch({ width: 1440, height: 1000 });
try {
  await browser.goto(base);
  await browser.evaluate(`(() => {
    btChoose('a', 'AVGO', '博通');
    btChoose('b', 'sz000651', '格力电器');
    $('bt-amt').value = '10000';
    $('bt-start').value = '2026-01';
    $('bt-end').value = '2026-03';
  })()`);
  assert.equal(await browser.evaluate(`$('bt-a').value`), '博通（AVGO）');
  assert.equal(await browser.evaluate(`$('bt-b').value`), '格力电器（sz000651）');
  await browser.evaluate(`btRun()`);
  assert.equal(await browser.evaluate(`BT.data.series.every(s => s.invested === 10000 && s.currency === 'CNY')`), true);
  assert.equal(await browser.evaluate(`BT.data.series.every(s => s.bookValue[0] === 10000 && s.value === 12000)`), true);
  assert.equal(await browser.evaluate(`$('bt-unit-hint').textContent`), '（人民币）');
  assert.equal(await browser.evaluate(`document.querySelectorAll('#bt-cards .nm').length`), 2);
  assert.equal(await browser.evaluate(`[...document.querySelectorAll('#bt-cards .nm')].every(e => e.textContent.includes('¥1.00 万'))`), true);
  assert.equal(await browser.evaluate(`$('bt-cards').textContent.includes('$')`), false);
  await browser.screenshot('tools/uicheck/shots/backtest-rmb-compare.png');
  await browser.evaluate(`btSetCursor(0)`);
  assert.equal(await browser.evaluate(`[...document.querySelectorAll('#bt-cards .mv')].every(e => e.textContent === '¥1.00 万')`), true);
  await browser.evaluate(`(async () => { btSetWay('dca'); $('bt-amt').value = '10000'; await btRun(); })()`);
  assert.equal(await browser.evaluate(`BT.data.series.every(s => s.invested === 30000)`), true);
  await browser.evaluate(`btSetCursor(0)`);
  assert.equal(await browser.evaluate(`[...document.querySelectorAll('#bt-cards .nm')].every(e => e.textContent.includes('¥1.00 万'))`), true);
  await browser.evaluate(`(async () => { btSetMode('single'); btSetWay('lump'); btChoose('one', 'AVGO', '博通'); await btRun(); })()`);
  assert.equal(await browser.evaluate(`BT.data.currency`), 'CNY');
  assert.equal(await browser.evaluate(`BT.data.value`), 12000);
  assert.equal(await browser.evaluate(`$('bt-one').value`), '博通（AVGO）');
  assert.equal(await browser.evaluate(`$('bt-cards').textContent.includes('$')`), false);
  await browser.evaluate(`(() => {
    $('bt-one').value = 'sz000651';
    $('bt-one').dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await browser.evaluate(`btRun()`);
  assert.equal(await browser.evaluate(`$('bt-one').value`), '格力电器（sz000651）');
  assert.equal(await browser.evaluate(`BT.data.ticker`), 'sz000651');
  console.log('PASS: names, equal RMB principal, mixed/US-only/single displays, DCA playback and typed-code resolution');
} finally {
  await browser.close();
}
