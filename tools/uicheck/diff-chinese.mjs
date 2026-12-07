/** Start diff_chinese_fixture.py first. No real model calls or production keys. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Browser } from './cdp.mjs';

const browser = await Browser.launch({width:1440, height:1000});
let checks = 0;
const check = (value, label) => { assert.ok(value, label); checks++; console.log(`PASS ${label}`); };
try {
  await browser.send('Page.addScriptToEvaluateOnNewDocument', {source:'window.EventSource = undefined;'});
  // 先清掉上一轮写进去的翻译缓存，否则「主题提示」那条断言会因为缓存命中而假红。
  // 这一步是测试准备，不是被测行为 —— 顺手把它的导航噪声清掉。
  await browser.goto('http://127.0.0.1:5174/api/__reset', {waitMs:300});
  browser.events.console.length = 0;
  browser.events.exceptions.length = 0;
  browser.events.failedRequests.length = 0;
  await browser.goto('http://127.0.0.1:5174/');
  await browser.waitFor(`document.querySelector('#list .reading-pair') !== null`);
  check(await browser.evaluate(`document.body.innerText.includes('年报变化 · 中文解读')`), 'Chinese heading explains the section');
  check(await browser.evaluate(`document.querySelector('#list').innerText.includes('业绩波动') && document.querySelector('#list').innerText.includes('已实现及未实现')`), 'both periods display faithful Chinese readings');
  // 删除线必须在**默认折叠**下就看得见 —— 曾经整段塞进 details，用户压根不知道有这个功能
  check(await browser.evaluate(`(() => {
    const dels = document.querySelectorAll('#list .chg.del .en');
    if (!dels.length) return false;
    return getComputedStyle(dels[0]).textDecorationLine === 'line-through';
  })()`), 'deleted fragments are struck through without expanding anything');
  check(await browser.evaluate(`getComputedStyle(document.querySelector('#list .mk.del')).textDecorationLine === 'line-through'`), 'the legend itself looks like what it describes');
  check(await browser.evaluate(`!document.querySelector('#list').innerText.includes('Further, our investments') && !document.querySelector('#list details').open`), 'English source is collapsed by default');
  await browser.click('#list details summary');
  check(await browser.evaluate(`document.querySelector('#list').innerText.includes('Further, our investments')`), 'original English remains available for checking');
  await browser.click('#list details summary');
  await browser.click('[data-tab="DEL"]');
  check(await browser.evaluate(`document.querySelector('#list').innerText.includes('业绩波动') && !document.querySelector('#list details').open`), 'removed tab defaults to Chinese');
  await browser.click('[data-tab="ADD"]');
  check(await browser.evaluate(`document.querySelector('#list').innerText.includes('主题提示') && !document.querySelector('#list').innerText.includes('Delivery may')`), 'unknown source honestly shows a Chinese topic hint');
  await browser.click('#list [data-translate]');
  await browser.waitFor(`document.querySelector('#list .reading-actions').innerText.includes('请先')`);
  check(await browser.evaluate(`document.getElementById('model-settings').open && !document.querySelector('#list [data-translate]').disabled`), 'unconfigured model guides setup without losing content');
  await browser.setInput('#model-key','fixture-key');
  await browser.click('#model-save');
  await browser.waitFor(`document.getElementById('model-state').textContent.includes('模型已配置')`);
  await browser.click('#list [data-translate]');
  await browser.waitFor(`document.querySelector('#list').innerText.includes('交付可能延迟至2027年')`);
  check(await browser.evaluate(`document.querySelector('#list').innerText.includes('模型翻译') && !document.querySelector('#list [data-translate]')`), 'translation replaces hint and is explicitly labelled');
  await browser.goto('http://127.0.0.1:5174/');
  await browser.waitFor(`document.querySelector('#list .reading-pair') !== null`);
  await browser.click('[data-tab="ADD"]');
  check(await browser.evaluate(`document.querySelector('#list').innerText.includes('交付可能延迟至2027年')`), 'translation persists after a fresh API request');
  await browser.click('[data-tab="MOD"]');
  await browser.evaluate(`document.querySelector('#list').parentElement.scrollIntoView({block:'start'})`);
  const output = path.join(os.tmpdir(),'filinglens-uicheck');
  fs.mkdirSync(output,{recursive:true});
  await browser.screenshot(path.join(output,'diff-chinese-fixture.png'));
  await browser.send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:false});
  check(await browser.evaluate(`(() => {const c=document.querySelector('.reading-pair').getBoundingClientRect(); return [...document.querySelectorAll('.reading-pair .reading-side')].every(e=>{const r=e.getBoundingClientRect();return r.left>=c.left-1 && r.right<=c.right+1;});})()`), 'Chinese comparison fits narrow screens');
  const report=browser.report();
  check(report.exceptions.length===0 && report.errors.length===0, 'no browser exceptions or request errors');
  console.log(JSON.stringify({checks,screenshot:path.join(output,'diff-chinese-fixture.png')}));
} finally { await browser.close(); }
