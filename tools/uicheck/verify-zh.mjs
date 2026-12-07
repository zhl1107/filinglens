/**
 * 临时验收脚本：把三处改动拍下来 —— 公司名大标题、差异清单中文化、新闻面板单栏。
 * 仅本地排查用，不属于交付物。
 *   node verify-zh.mjs
 */
import { Browser } from './cdp.mjs';
import os from 'node:os';
import path from 'node:path';

const SHOTS = path.join(os.tmpdir(), 'filinglens-uicheck');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const b = await Browser.launch({ width: 1440, height: 1000 });
await b.goto('http://127.0.0.1:5173/');
await sleep(2500);

// NVDA 走缓存很快就回来了
await b.setInput('#ticker', 'NVDA');
await sleep(700);            // 等下拉的防抖先落地，否则 Esc 之后它又弹回来
await b.pressKey('Escape');
await sleep(300);
await b.evaluate(`document.getElementById('go').click()`);
await b.waitFor(
  `/分析完成|暂时无法对比/.test(document.getElementById('status').textContent)`,
  { label: 'NVDA 结果', timeoutMs: 180000 },
);
await sleep(1200);

const head = await b.evaluate(`(() => {
  const t = document.getElementById('cur-target');
  const s = document.getElementById('cur-sub');
  const cs = getComputedStyle(t);
  return { text: t.textContent, sub: s.textContent,
           size: cs.fontSize, weight: cs.fontWeight };
})()`);
console.log('公司名大标题：', JSON.stringify(head, null, 0));

const zh = await b.evaluate(`(() => {
  const z = document.getElementById('zh-source');
  const first = document.querySelector('#list .item, #list .card, #list > div');
  return {
    src: z ? z.textContent.trim() : '(无 zh-source 元素)',
    first: first ? first.innerText.replace(/\\n+/g, ' | ').slice(0, 420) : '(空)',
    marks: document.querySelectorAll('#list mark').length,
  };
})()`);
console.log('中文层提示：', zh.src);
console.log('高亮标记数：', zh.marks);
console.log('第一条：', zh.first);

await b.evaluate(`document.getElementById('list').scrollIntoView({block:'start'})`);
await sleep(400);
await b.screenshot(path.join(SHOTS, 'zh-01-头部与差异.png'));

// 新闻面板
await b.evaluate(`document.getElementById('news-list').scrollIntoView({block:'start'})`);
await sleep(600);
const news = await b.evaluate(`(() => {
  const el = document.getElementById('news-list');
  return el ? el.innerText.replace(/\\n+/g, ' | ').slice(0, 500) : '(无新闻面板)';
})()`);
console.log('新闻面板：', news);
await b.screenshot(path.join(SHOTS, 'zh-02-新闻.png'));

await b.close();
console.log('截图目录：', SHOTS);
