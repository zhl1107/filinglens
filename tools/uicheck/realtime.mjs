/**
 * 实时化改造的端到端检查。
 *
 * 页面这一轮加了四样东西，都是「只在真跑起来时才会暴露问题」的类型：
 *   1. SSE 长连接（写错了会一直挂着、或者看着连上其实收不到帧）
 *   2. 价格闪动（CSS 动画同名 class 连续加不会重播，这个坑很隐蔽）
 *   3. 分时图（ECharts 在 display:none / 零尺寸容器里初始化会静默回落成 100px）
 *   4. 事件新闻（异步 + 多源，容易在切标的时留下上一只票的内容）
 *
 * 所以这里全部按「严格到能区分中间态」的方式断言，而不是只截图看看。
 *
 * 用法：node uicheck/realtime.mjs  （要求 5173 已经在跑）
 */
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Browser } from './cdp.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BASE = process.env.FL_BASE || 'http://127.0.0.1:5173';
const SHOTS = path.join(HERE, 'shots');

let pass = 0;
let fail = 0;
function check(ok, label, extra) {
  if (ok) {
    pass += 1;
    console.log(`  ✅ ${label}`);
  } else {
    fail += 1;
    console.log(`  ❌ ${label}${extra === undefined ? '' : '  → ' + JSON.stringify(extra)}`);
  }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const b = await Browser.launch({ width: 1440, height: 1000 });
try {
  await b.goto(BASE);

  // ---------- 1. 首屏与报价行 ----------
  console.log('\n【1】首屏与报价行');
  await b.waitFor(`!!document.querySelector('#quote-line')`, { label: '报价行存在' });
  await b.waitFor(
    `(() => { const e = document.querySelector('#quote-line');
              return e && e.style.display !== 'none' && /\\d/.test(e.textContent || ''); })()`,
    { label: '报价行已填上数字', timeoutMs: 45000 },
  );
  const q1 = await b.evaluate(`(() => {
    const t = (id) => (document.getElementById(id) || {}).textContent || '';
    return { session: t('ql-session'), price: t('ql-price'), chg: t('ql-chg'),
             sub: t('ql-sub'), stream: t('ql-stream'),
             streamShown: (document.getElementById('ql-stream') || {}).style?.display };
  })()`);
  console.log('     ', JSON.stringify(q1, null, 0));
  check(Number(q1.price) > 0, '价格是正数', q1.price);
  check(/[+-]?\d/.test(q1.chg), '涨跌幅有内容', q1.chg);
  check(['盘前', '盘中', '交易中', '盘后', '收盘'].some((x) => q1.session.includes(x)),
        '时段标签是已知取值', q1.session);

  // ---------- 2. SSE 通道 ----------
  console.log('\n【2】SSE 实时通道');
  await b.waitFor(`(document.getElementById('ql-stream')||{}).textContent?.includes('实时')`,
                  { label: '实时徽章出现', timeoutMs: 25000 });
  const badge = await b.evaluate(`document.getElementById('ql-stream').textContent`);
  const cls = await b.evaluate(`document.getElementById('ql-stream').className`);
  check(/秒一推/.test(badge), '徽章写明了推送节奏', badge);
  check(cls.includes('on'), '徽章状态是「已连通」', cls);

  // ---------- 3. tick 是否真的在更新数字 ----------
  // 这一节原来断言「22 秒内价格必须变过」。那条**本来就是偶发的**：
  // 盘前和刚开盘那几分钟成交很薄，价格原地不动 20 秒是正常的市场行为，
  // 但断言会红 —— 红的是市场，不是代码，最容易被误判成「实时功能坏了」。
  //
  // 改成两件事：数**到达的 tick**（服务端每秒一推，与价格变没变无关），
  // 再核对「页面显示的数字 == 最后一个 tick 的数字」。
  // 这两条合起来才是「不是死数字」的准确含义，而且不受行情冷热影响。
  console.log('\n【3】数字是否跟着 tick 动');
  await b.evaluate(`(() => {
    window.__tickN = 0; window.__tickLast = null;
    const orig = window.applyTick;
    window.applyTick = function (t, f) {
      window.__tickN += 1;
      if (t && t.price != null) window.__tickLast = t.price;
      return orig.apply(this, [t, f]);
    };
    return true;
  })()`);
  const seen = new Set();
  const t0 = Date.now();
  while (Date.now() - t0 < 8000) {
    const p = await b.evaluate(`document.getElementById('ql-price').textContent`);
    if (p) seen.add(p);
    await sleep(700);
  }
  const tk = await b.evaluate(`({
    n: window.__tickN || 0,
    last: window.__tickLast,
    shown: document.getElementById('ql-price').textContent,
  })`);
  console.log(`     8 秒内收到 ${tk.n} 个 tick，期间出现的价格取值：${[...seen].join(' , ') || '(空)'}`);
  check(tk.n >= 4, '推送每秒都在递 tick（通道确实在送数）', `${tk.n} 个 / 8 秒`);
  check(tk.last != null && Math.abs(Number(tk.shown) - Number(tk.last)) < 0.011,
        '页面显示的就是最后一个 tick 的数字（不是冻结的旧值）',
        `显示 ${tk.shown} / tick ${tk.last}`);
  if (seen.size >= 2) {
    console.log(`     （顺带：这段时间价格确实动过，${[...seen].join(' → ')}）`);
  } else {
    console.log('     （这段时间源站报价没动 —— 薄成交时段的正常现象，不算失败）');
  }

  const age = await b.evaluate(`document.getElementById('ql-age').textContent`);
  check(/刚刚刷新|1 秒前刷新|2 秒前刷新|3 秒前刷新/.test(age || ''),
        '「N 秒前刷新」跟上了推送（≤3 秒）', age);

  // ---------- 4. 分时图 ----------
  console.log('\n【4】当日分时图');
  await b.waitFor(`(() => {
      const c = document.querySelector('#intraday-chart canvas');
      return c && c.width > 300 && c.height > 100;
    })()`, { label: '分时 canvas 尺寸正常', timeoutMs: 40000 }).catch(() => {});
  const iv = await b.evaluate(`(() => {
    const c = document.querySelector('#intraday-chart canvas');
    const side = document.getElementById('intraday-side') || {};
    return { hasCanvas: !!c, w: c ? c.width : 0, h: c ? c.height : 0,
             side: (side.textContent || '').replace(/\\s+/g, ' ').trim() };
  })()`);
  console.log('     ', JSON.stringify(iv));
  // 100 是 ECharts 在零尺寸容器里的静默回落值，所以下界必须远离它
  check(iv.hasCanvas && iv.w > 300, '分时 canvas 真的撑开了（>300px）', iv.w);
  check(/昨收/.test(iv.side) && /最高/.test(iv.side), '侧面栏有昨收/最高等字段', iv.side);

  // ---------- 5. 事件与新闻 ----------
  console.log('\n【5】事件与新闻');
  await b.waitFor(`(() => {
      const l = document.getElementById('news-list');
      return l && l.querySelectorAll('.news-item').length >= 1;
    })()`, { label: '个股事件/新闻出现', timeoutMs: 60000 });
  const nw = await b.evaluate(`(() => {
    const l = document.getElementById('news-list');
    const w = document.getElementById('wire-list');
    const evs = [...l.querySelectorAll('.news-item .nk')].map((x) => x.textContent);
    const first = (l.querySelector('.news-item .nt a') || {}).textContent || '';
    const href = (l.querySelector('.news-item .nt a') || {}).href || '';
    return { n: l.querySelectorAll('.news-item').length,
             wire: w.querySelectorAll('.news-item').length,
             events: evs.filter((x) => x === '事件').length,
             first: first.slice(0, 50), href,
             note: (document.getElementById('news-note') || {}).textContent || '' };
  })()`);
  console.log('     ', JSON.stringify(nw));
  check(nw.n >= 1, '个股侧有条目', nw.n);
  check(nw.wire >= 1, '大盘快讯侧有条目', nw.wire);
  check(nw.events >= 1, '含 SEC 法定事件条目', nw.events);
  check(/^https?:/.test(nw.href), '条目带外链（点得开原文）', nw.href);
  check(/不做摘要|不做解读/.test(nw.note), '口径声明随结果一起出现', nw.note.slice(0, 40));

  await b.screenshot(path.join(SHOTS, 'realtime-full.png'), { fullPage: true });

  // ---------- 6. 切换标的时旧内容必须清掉 ----------
  //
  // 这里的断言刻意写成「不等于上一只票的价」而不是「等于空」：
  // 清空是同步的，但新标的的报价可能在一两百毫秒内就回来了（走缓存时）。
  // 断言「1200ms 后还是空」会依赖源站快慢，是条不稳的用例；
  // 而不变量是「页面上绝不会出现上一只票的数字」，这条在任何时序下都该成立。
  console.log('\n【6】切换标的');
  const before = await b.evaluate(`document.getElementById('ql-price').textContent`);
  console.log('     切换前（NVDA）价格 =', before);
  await b.setInput('#ticker', 'TSLA');
  await b.click('#go');
  await sleep(1200);
  const immediately = await b.evaluate(`(() => ({
      news: document.getElementById('news-list').querySelectorAll('.news-item').length,
      ivSide: (document.getElementById('intraday-side').textContent || '').trim().length,
      price: document.getElementById('ql-price').textContent,
    }))()`);
  check(immediately.price === '–' || immediately.price === '' || immediately.price !== before,
        '没有残留上一只票的价格', immediately);
  await b.waitFor(`(() => {
      const t = document.getElementById('news-target');
      const l = document.getElementById('news-list');
      return t && t.textContent.includes('TSLA')
             && l && (l.querySelectorAll('.news-item').length >= 1
                      || /没有取到/.test(l.textContent));
    })()`, { label: 'TSLA 的新闻加载完成', timeoutMs: 90000 }).catch(() => {});
  await b.waitFor(`(() => {
      const c = document.querySelector('#intraday-chart canvas');
      return c && c.width > 300
             && /TSLA|特斯拉/.test((document.getElementById('intraday-note')||{}).textContent || '');
    })()`, { label: 'TSLA 分时加载完成', timeoutMs: 40000 }).catch(() => {});
  const after = await b.evaluate(`(() => ({
      target: document.getElementById('news-target').textContent,
      ivNote: (document.getElementById('intraday-note').textContent || '').slice(0, 80),
      stream: document.getElementById('ql-stream').textContent,
    }))()`);
  console.log('     ', JSON.stringify(after));
  check(after.target.includes('TSLA'), '新闻面板标题已切到 TSLA', after.target);
  check(/特斯拉/.test(after.ivNote), '分时面板已切到特斯拉', after.ivNote);
  check(/实时/.test(after.stream), '切换后实时通道重新建立', after.stream);

  await b.screenshot(path.join(SHOTS, 'realtime-tsla.png'), { fullPage: true });

  // ---------- 7. 运行期错误 ----------
  console.log('\n【7】运行期错误');
  const rep = b.report();
  const errs = (rep.consoleErrors || []).concat(rep.exceptions || []);
  // 长连接页面被我们主动关掉时，浏览器必然会记一条 EventSource/net 日志，那不是缺陷
  const real = errs.filter((e) => !/EventSource|ERR_ABORTED|net::ERR/i.test(String(e)));
  check(real.length === 0, '没有前端运行期错误', real.slice(0, 3));
} finally {
  await b.close();
}

console.log('\n' + '='.repeat(60));
console.log(`结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail === 0 ? 0 : 1);
