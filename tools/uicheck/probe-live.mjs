// 抓「点击刷新后 #live-refresh 变 null」的现场
import { Browser } from './cdp.mjs';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const b = await Browser.launch({ width: 1400, height: 1000 });
try {
  await b.goto('http://127.0.0.1:5173/');
  await b.waitFor(`document.getElementById('live-state').textContent.trim() !== '读取中…'`,
    { timeoutMs: 60000 });

  await b.evaluate(`(() => {
    window.__errs = [];
    window.addEventListener('error', e => window.__errs.push('error: ' + (e.message||e)));
    window.addEventListener('unhandledrejection', e => window.__errs.push('rej: ' + (e.reason && (e.reason.stack||e.reason.message||e.reason))));
    return true;
  })()`);

  console.log('点击前 存在=', await b.evaluate(`!!document.getElementById('live-refresh')`),
              ' id 数量=', await b.evaluate(`document.querySelectorAll('#live-refresh').length`),
              ' 文本=', await b.evaluate(`document.getElementById('live-refresh').textContent`));

  await b.evaluate(`document.getElementById('live-refresh').click()`);
  console.log('已点击');

  for (let i = 0; i < 40; i++) {
    await sleep(500);
    const st = await b.evaluate(`(() => ({
      exists: !!document.getElementById('live-refresh'),
      txt: document.getElementById('live-refresh') ? document.getElementById('live-refresh').textContent : null,
      liveBox: document.querySelectorAll('.live').length,
      liveHtmlLen: (document.querySelector('.live') || {}).innerHTML ? document.querySelector('.live').innerHTML.length : -1,
      ready: document.readyState,
      href: location.href.slice(-30),
      errs: (window.__errs || []).length
    }))()`);
    console.log(`[${(i * 0.5).toFixed(1)}s]`, JSON.stringify(st));
    if (!st.exists) {
      console.log('  >>> 变 null 了，抓 .live 容器的实际 HTML：');
      console.log('  ', await b.evaluate(`(document.querySelector('.live')||{}).outerHTML || '容器也没了'`));
      break;
    }
    if (st.txt === '立即刷新' && i > 1) { console.log('  >>> 已恢复正常'); break; }
  }
  const errs = await b.evaluate('window.__errs');
  console.log('页面异常：', errs.length ? JSON.stringify(errs).slice(0, 900) : '无');
} catch (e) {
  console.log('探针异常：', e.message);
} finally {
  await b.close();
}
