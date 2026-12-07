/** Start global_ask_fixture.py first. Uses the real template and /api/ask route. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Browser } from './cdp.mjs';

const b = await Browser.launch({ width: 1440, height: 1000, headless: true });
let checks = 0;
const check = (condition, label) => { assert.ok(condition, label); checks++; console.log(`PASS ${label}`); };
const out = path.join(os.tmpdir(), 'filinglens-uicheck');
fs.mkdirSync(out, { recursive: true });
try {
  await b.send('Page.addScriptToEvaluateOnNewDocument', { source: `
    window.__askBodies = [];
    const nativeFetch = window.fetch.bind(window);
    window.fetch = (url, opts) => {
      if (String(url) === '/api/ask') window.__askBodies.push(JSON.parse(opts.body));
      return nativeFetch(url, opts);
    };
    window.EventSource = undefined;
  ` });
  await b.goto('http://127.0.0.1:5174/');
  await b.waitFor(`document.getElementById('ask-scope').textContent === '全市场问答'`);
  check(await b.evaluate(`document.getElementById('ticker').value === 'NVDA'`), 'chart starts with NVDA');

  async function ask(q, enter = false) {
    await b.setInput('#ask-input', q);
    if (enter) await b.pressKey('Enter'); else await b.click('#ask-go');
    await b.waitFor(`!document.getElementById('ask-go').disabled && document.getElementById('ask-badges').children.length > 0`, { timeoutMs: 15000 });
    return b.evaluate(`({answer: document.getElementById('ask-answer').textContent,
      badges: document.getElementById('ask-badges').textContent,
      sources: document.getElementById('ask-src-body').textContent})`);
  }

  let r = await ask('十月份有什么公司出财报');
  check(r.answer.includes('-10-01') && r.answer.includes('-10-31') && r.answer.includes('Apple fixture') && r.answer.includes('Microsoft fixture'), 'month question queries multiple companies for the whole month');
  check(!r.answer.includes('NVDA') && r.badges.includes('全市场'), 'chart company does not leak into global answer');
  check(r.sources.includes('get_earnings_calendar'), 'calendar source is expandable');
  await b.evaluate(`document.getElementById('ask-card').scrollIntoView({block:'start'})`);
  await b.screenshot(path.join(out, 'global-ask-calendar-fixture.png'));

  await b.setInput('#ticker', 'AAPL');
  await b.click('#go');
  r = await ask('微软现在多少钱', true);
  check(r.answer.includes('MSFT') && !r.answer.includes('AAPL'), 'question company wins after switching chart; Enter submits');
  check(await b.evaluate(`document.getElementById('ask-scope').textContent === '全市场问答'`), 'scope remains global after chart change');

  await b.setInput('#ticker', '');
  r = await ask('苹果和微软的营收分别是多少');
  check(r.answer.includes('【AAPL】') && r.answer.includes('【MSFT】'), 'two companies are answered separately with no chart selection');
  check(r.badges.includes('AAPL / MSFT'), 'actual companies are shown in answer badges');
  check(await b.evaluate(`window.__askBodies.every(body => Object.keys(body).length === 1 && typeof body.q === 'string')`), 'browser sends only the question, without chart ticker');
  await b.evaluate(`document.getElementById('ask-card').scrollIntoView({block:'start'})`);
  await b.screenshot(path.join(out, 'global-ask-companies-fixture.png'));

  r = await ask('现在多少钱');
  check(r.answer.includes('代码或公司名') && !r.answer.includes('$123.45'), 'missing company asks for clarification and removes previous answer');
  await b.click('#ask-chips [data-ask="本月有哪些公司出财报"]');
  await b.waitFor(`!document.getElementById('ask-go').disabled && document.getElementById('ask-answer').textContent.includes('财报日历')`);
  check(await b.evaluate(`document.getElementById('ask-input').value === '本月有哪些公司出财报'`), 'global calendar shortcut works without selecting a company');
  check(b.report().exceptions.length === 0 && b.report().errors.length === 0, 'no uncaught JavaScript exceptions or console errors');
  console.log(JSON.stringify({ checks, screenshots: out }));
} finally {
  await b.close();
}
