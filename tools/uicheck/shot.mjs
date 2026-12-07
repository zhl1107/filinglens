/**
 * 只截「报价行 + 分时 + 新闻」这几块，用来肉眼确认视觉。
 * 全页截图在 1440 宽的画布上会被缩得看不清。
 */
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Browser } from './cdp.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BASE = process.env.FL_BASE || 'http://127.0.0.1:5173';
const SHOTS = path.join(HERE, 'shots');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const b = await Browser.launch({ width: 1400, height: 900 });
try {
  await b.goto(BASE);
  await b.waitFor(`(() => {
      const e = document.querySelector('#quote-line');
      return e && e.style.display !== 'none' && /\\d/.test(e.textContent || '');
    })()`, { label: '报价就绪', timeoutMs: 45000 });
  await b.waitFor(`(() => {
      const c = document.querySelector('#intraday-chart canvas');
      return c && c.width > 300;
    })()`, { label: '分时就绪', timeoutMs: 40000 });
  await b.waitFor(`document.querySelectorAll('#news-list .news-item').length >= 1`,
                  { label: '新闻就绪', timeoutMs: 60000 });
  await sleep(2500);        // 让价格多跳几次，截到「实时」状态

  // 报价行 + K 线
  await b.evaluate(`document.querySelector('.card:nth-of-type(4)')?.scrollIntoView?.()`);
  await b.screenshot(path.join(SHOTS, 'shot-quote.png'));

  await b.evaluate(`document.getElementById('intraday-chart').scrollIntoView({block:'center'})`);
  await sleep(400);
  await b.screenshot(path.join(SHOTS, 'shot-intraday.png'));

  await b.evaluate(`document.getElementById('news-list').scrollIntoView({block:'start'})`);
  await sleep(400);
  await b.screenshot(path.join(SHOTS, 'shot-news.png'));

  const rep = b.report();
  console.log('console errors:', (rep.consoleErrors || []).length,
              ' exceptions:', (rep.exceptions || []).length);
} finally {
  await b.close();
}
console.log('done');
