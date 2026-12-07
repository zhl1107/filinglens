/** Offline integration: run global_ask_fixture.py on 5174 first. No real key or paid API. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { Browser } from './cdp.mjs';

const browser = await Browser.launch({ width: 1440, height: 1000 });
let checks = 0;
const check = (value, label) => { assert.ok(value, label); checks++; console.log(`PASS ${label}`); };
try {
  await browser.send('Page.addScriptToEvaluateOnNewDocument', {source: 'window.EventSource = undefined;'});
  await browser.goto('http://127.0.0.1:5174/');
  await browser.waitFor(`document.getElementById('model-state').textContent.includes('尚未配置')`);
  check(await browser.evaluate(`document.getElementById('knowledge-state').textContent.includes('17 份文档')`), 'knowledge storage and real document count are visible');
  await browser.click('#model-settings summary');
  await browser.click('#model-save');
  await browser.waitFor(`document.getElementById('model-feedback').textContent.includes('未保存')`);
  check(await browser.evaluate(`document.getElementById('model-feedback').textContent.includes('API Key')`), 'missing key is explained');

  await browser.setInput('#model-key', 'bad-fixture-key');
  await browser.click('#model-save');
  await browser.waitFor(`document.getElementById('model-feedback').textContent.includes('无效')`);
  check(await browser.evaluate(`document.getElementById('model-state').textContent.includes('尚未配置')`), 'failed test does not activate model');

  await browser.setInput('#model-key', 'fixture-key');
  await browser.click('#model-save');
  await browser.waitFor(`document.getElementById('model-state').textContent.includes('模型已配置')`);
  check(await browser.evaluate(`document.getElementById('model-feedback').textContent.includes('测试通过')`), 'connection and tool test can be saved');
  check(await browser.evaluate(`document.getElementById('model-key').value === '' && document.getElementById('model-key').type === 'password'`), 'key input is masked and cleared after saving');
  const status = await browser.evaluate(`fetch('/api/model').then(r=>r.text())`);
  check(!status.includes('fixture-key'), 'saved key is not returned by status API');

  await browser.setInput('#ask-input', '帮我写一段工作计划');
  await browser.click('#ask-go');
  await browser.waitFor(`document.getElementById('ask-answer').textContent.includes('离线模型测试回答')`);
  check(await browser.evaluate(`document.getElementById('ask-badges').textContent.includes('大模型问答') && document.getElementById('ask-badges').textContent.includes('通用知识')`), 'model handles open question immediately without server restart');
  await browser.evaluate(`document.getElementById('ask-src').open = true`);
  check(await browser.evaluate(`document.getElementById('ask-src-body').textContent.includes('没有查询实时数据')`), 'general knowledge does not claim live sources');
  await browser.goto('http://127.0.0.1:5174/');
  await browser.waitFor(`document.getElementById('model-state').textContent.includes('模型已配置')`);
  check(await browser.evaluate(`document.getElementById('model-key').value === ''`), 'refresh preserves configuration without exposing key');
  await browser.click('#model-settings summary');
  await browser.evaluate(`document.getElementById('ask-card').scrollIntoView({block:'start'})`);
  const output = path.join(os.tmpdir(), 'filinglens-uicheck');
  fs.mkdirSync(output, {recursive:true});
  await browser.screenshot(path.join(output, 'model-settings-fixture.png'));
  await browser.send('Emulation.setDeviceMetricsOverride', {width:390, height:844, deviceScaleFactor:1, mobile:false});
  check(await browser.evaluate(`(() => {const a = document.getElementById('model-settings').getBoundingClientRect(); return [...document.querySelectorAll('.model-fields input')].every(e => {const r=e.getBoundingClientRect(); return r.left >= a.left && r.right <= a.right;});})()`), 'settings fields fit a narrow screen');
  const report = browser.report();
  const unexpected = report.errors.filter(e => !(e.url.includes('127.0.0.1:5174/api/model') && /400/.test(e.text)));
  check(report.exceptions.length === 0 && unexpected.length === 0, 'no unexpected browser errors (two invalid-key requests intentionally return 400)');
  console.log(JSON.stringify({checks, screenshot:path.join(output, 'model-settings-fixture.png')}));
} finally {
  await browser.close();
}
