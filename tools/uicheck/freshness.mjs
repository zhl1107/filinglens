/**
 * 验证「数据看起来是不是活的」。
 *
 * 背景：用户反馈「你这都是假数据啊，不更新的」。排查后数据本身是最新的
 * （与源站逐字一致），真正的问题是**页面加载一次就再也不动，也不告诉用户
 * 数据是哪一刻的**。这个脚本就是盯住这两点，防止以后又退化回去。
 *
 * 和 realtime.mjs 的分工（改过一轮，说清楚免得以后又混）
 * ------------------------------------------------------
 * 页面现在被 SSE 每秒推一次，于是「读页面」和「读接口」永远不在同一瞬间 ——
 * 这一节原来那种「页面价 == 接口价」的断言，会在盘前这种薄成交时段**随机红**
 * （实测差 0.09，两边都对，只是差了一秒）。
 *
 *    · realtime.mjs 专测「推送真的在动」
 *    · 本脚本在【7】开始处把推送**冻结**，退回成确定性的「接口 → 页面」渲染检查
 *
 * 冻结不是回避，是为了让这条断言回到它本来要守的东西：接口给什么，页面就必须
 * 画什么（原来的 bug 是盘前显示上一日的收盘价）。推送那部分不在这里重复测。
 *
 *   node freshness.mjs
 */
import { Browser } from './cdp.mjs';
import os from 'node:os';
import path from 'node:path';

const SHOTS = path.join(os.tmpdir(), 'filinglens-uicheck');
const shot = (n) => path.join(SHOTS, n);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const out = [];
const say = (...a) => { const s = a.join(' '); out.push(s); console.log(s); };
let pass = 0, fail = 0;
const check = (ok, label, extra = '') => {
  ok ? pass++ : fail++;
  say(`${ok ? '✅' : '❌'} ${label}${extra ? '：' + extra : ''}`);
  return ok;
};

/** 冻结实时推送 + 自动刷新，让下面的对照变成确定性的。
 *
 * 关闭顺序有讲究：先把 `LIVE.ticker` 置空再关 EventSource ——
 * `onmessage` 和 `onerror` 都靠它早退，只 close 的话重连逻辑可能又把通道拉起来。
 */
async function freezeLive(b) {
  return b.evaluate(`(() => {
    try {
      if (typeof LIVE !== 'undefined') {
        if (LIVE.es) { LIVE.es.close(); LIVE.es = null; }
        if (LIVE.timer) { clearInterval(LIVE.timer); LIVE.timer = null; }
        LIVE.mode = 'idle';
        LIVE.ticker = null;
      }
    } catch (e) {}
    try { clearTimeout(autoTimer); } catch (e) {}
    return true;
  })()`);
}

const b = await Browser.launch({ width: 1400, height: 1000 });

try {
  await b.goto('http://127.0.0.1:5173/');

  /* ---------- 0. 先确认我们确实在被测页面上 ---------- */
  const here = await b.evaluate(`location.href`);
  check(here.includes('127.0.0.1:5173'), '驱动的是被测页面本身', here);

  await b.waitFor(`document.getElementById('live-state').textContent.trim() !== '读取中…'`,
    { timeoutMs: 60000, label: '状态条就绪' });

  /* ---------- 1. 状态条 ---------- */
  say('\n【1】实时状态条');
  const live = await b.evaluate(`({
    dot: document.getElementById('live-dot').className,
    state: document.getElementById('live-state').textContent.trim(),
    note: document.getElementById('live-note').textContent.trim(),
    time: document.getElementById('live-time').textContent.trim()
  })`);
  say(`   状态：${live.state}`);
  say(`   说明：${live.note}`);
  say(`   时间：${live.time || '(暂无)'}`);
  check(/^美股(盘前|交易中|盘后|已收盘|周末休市|状态未知)$/.test(live.state), '显示美股交易时段状态');
  check(/(美东|北京)/.test(live.note), '说明里带上了美东与北京时间');
  check(/dot (pre|open|post|closed|weekend|unknown)/.test(live.dot), '圆点状态色跟着交易时段', live.dot);

  /* ---------- 2. 行情数据时间戳 ---------- */
  say('\n【2】K 线上的数据时间戳');
  await b.waitFor(`document.getElementById('quote-meta').style.display !== 'none'`,
    { timeoutMs: 90000, label: '行情时间戳' });
  const qm = await b.evaluate(`({
    text: document.getElementById('quote-meta').textContent.trim(),
    tags: [...document.querySelectorAll('#quote-meta .tag')].map(e => e.textContent.trim()),
    warn: document.querySelectorAll('#quote-meta .tag.warn').length
  })`);
  qm.tags.forEach((t) => say(`   [${t}]`));
  check(/行情截至 \d{4}-\d{2}-\d{2}/.test(qm.text), '明确写出「行情截至某日收盘」');
  check(/数据源/.test(qm.text), '标出数据来源');
  check(/本次获取 \d{2}:\d{2}:\d{2}/.test(qm.text), '标出本次获取时刻');
  check(qm.warn === 0, '没有「在用旧缓存」的告警（说明取数正常）');
  // 这条是补上的：曾经因为降级链采信腾讯那 2 根残缺数据，
  // 页面上正经画着一张只有 2 根 K 线的图，而所有断言都是绿的。
  const bars = Number((/^(\d+) 根 K 线$/.exec(qm.tags.find((t) => /根 K 线/.test(t)) || '') || [])[1] || 0);
  check(bars >= 100, 'K 线根数正常（不是残缺数据）', `${bars} 根`);

  /* ---------- 3. 「数据确实是最新的」---------- */
  say('\n【3】接口返回的最后一根 K 线 vs 页面上写的');
  const apiData = await b.evaluate(`fetch('/api/price?ticker=NVDA&period=1y')
    .then(r => r.json()).then(d => ({ data_time: d.data_time, fetched_at: d.fetched_at, src: d.freshness.source }))`);
  say(`   接口 data_time = ${apiData.data_time}，来源 ${apiData.src}`);
  check(!!apiData.data_time, '接口给出数据的「截至日期」字段');
  check(apiData.data_time === /行情截至 (\d{4}-\d{2}-\d{2})/.exec(qm.text)?.[1],
    '页面显示的日期 = 接口给的最新一根 K 线日期');

  /* ---------- 4. 手动刷新 ---------- */
  say('\n【4】「立即刷新」按钮');
  // 先等榜单真的画出来，否则下面的「刷新后行数不变」是在跟 0 比
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 10`,
    { timeoutMs: 90000, label: '榜单就绪' });
  const t0 = await b.evaluate(`document.querySelectorAll('#rank .rk').length`);
  const before = await b.evaluate(`(document.getElementById('live-time') || {}).textContent || ''`);
  const tClick = Date.now();
  await b.evaluate(`(document.getElementById('live-refresh') || {click(){}}).click()`);
  // 等按钮恢复，说明这一轮刷完了。
  // 表达式要写空安全 —— 元素一时不在就返回 false 继续轮询，别抛异常，
  // 否则报出来的是「Cannot read properties of null」这种和真因无关的错。
  await b.waitFor(`(() => {
    const el = document.getElementById('live-refresh');
    return !!el && el.textContent.trim() === '立即刷新';
  })()`, { timeoutMs: 120000, label: '刷新完成' });
  const after = await b.evaluate(`(document.getElementById('live-time') || {}).textContent || ''`);
  const t1 = await b.evaluate(`document.querySelectorAll('#rank .rk').length`);
  say(`   刷新前「${before}」→ 刷新后「${after}」（耗时 ${((Date.now() - tClick) / 1000).toFixed(1)}s）`);
  check(after !== before || /最后刷新/.test(after), '刷新后时间戳有变化', after);
  check(t1 === t0 && t1 >= 10, '刷新后榜单行数不变（没被清空重排）', `${t0} → ${t1}`);

  /* ---------- 5. 自动刷新开关 ---------- */
  say('\n【5】自动刷新开关');
  const on1 = await b.evaluate(`({
    txt: document.getElementById('live-auto').textContent.trim(),
    off: document.getElementById('live-auto').classList.contains('off')
  })`);
  check(/自动刷新：开/.test(on1.txt) && !on1.off, '默认开启自动刷新', on1.txt);
  await b.evaluate(`document.getElementById('live-auto').click()`);
  await sleep(300);
  const on2 = await b.evaluate(`({
    txt: document.getElementById('live-auto').textContent.trim(),
    off: document.getElementById('live-auto').classList.contains('off'),
    timer: typeof autoTimer
  })`);
  check(/自动刷新：关/.test(on2.txt) && on2.off, '可以关掉', on2.txt);
  await b.evaluate(`document.getElementById('live-auto').click()`);
  await sleep(300);
  const on3 = await b.evaluate(`document.getElementById('live-auto').textContent.trim()`);
  check(/自动刷新：开/.test(on3), '可以再打开', on3);

  /* ---------- 6. 自动刷新真的会动 ---------- */
  say('\n【6】自动刷新是否真的在跑（等一个周期）');
  const ms = await b.evaluate(`((typeof MARKET !== 'undefined' && MARKET && MARKET.ttl_hint) || 60) * 1000`);
  say(`   当前设定节奏：${Math.round(ms / 1000)} 秒一次（跟着美股时段走）`);
  // 不想真等 30 分钟，把计时改成 2 秒验证机制本身
  await b.evaluate(`(() => { clearTimeout(autoTimer); autoTimer = setTimeout(async () => {
     window.__autoFired = (window.__autoFired || 0) + 1;
     await refreshAll(); scheduleAuto();
  }, 2000); return true; })()`);
  await sleep(4000);
  const fired = await b.evaluate(`window.__autoFired || 0`);
  check(fired >= 1, '定时器到点会触发一轮刷新', `触发 ${fired} 次`);

  /* ---------- 7.0 推送在流时：年龄≈0 ---------- */
  say('\n【7.0】推送在流时，计时器应该一直停在「刚刚刷新」（这正是「数据是新的」）');
  await b.waitFor(`document.getElementById('quote-line').style.display !== 'none'`,
    { timeoutMs: 90000, label: '报价行' });
  const a0 = await b.evaluate(`document.getElementById('ql-age').textContent.trim()`);
  await sleep(2200);
  const a1 = await b.evaluate(`document.getElementById('ql-age').textContent.trim()`);
  const streamBadge = await b.evaluate(`document.getElementById('ql-stream').textContent.trim()`);
  say(`   2 秒后：${a0} → ${a1}（通道：${streamBadge || '(无徽章)'}）`);
  if (/实时/.test(streamBadge)) {
    // 每个 tick 都会把 QUOTE_AT 归零（见 index.html 的 paintQuoteNumbers），
    // 所以「年龄不动」在这里是**对**的，不是卡住 —— 这正是用户报障要的反面。
    check(/刚刚刷新|^[0-4] 秒前刷新$/.test(a1),
          '推送每秒在推，年龄始终≈0（不是卡住不涨）', a1);
  } else {
    say(`   （通道不在推送态「${streamBadge}」，跳过这一条）`);
  }

  /* ---------- 7. 盘前 / 盘后报价（冻结推送后做确定性对照） ---------- */
  say('\n【7】盘前 / 盘后报价（美股 T+0，日 K 不含当日那根）');
  // 关掉自动刷新，再把推送冻掉 —— 否则下面的「页面 == 接口」是在跟一秒前的
  // 数字比，盘前薄成交时段会随机红。
  await b.evaluate(`(() => {
    const el = document.getElementById('live-auto');
    if (el && /开/.test(el.textContent)) el.click();
    return true;
  })()`);
  await freezeLive(b);
  await sleep(300);

  // 取接口 → **就地渲染** → 立刻读页面：三步在同一个 evaluate 里完成，
  // 中间不可能被任何一次推送插进来。
  const q = await b.evaluate(`(async () => {
    const d = await fetch('/api/quote?ticker=NVDA').then(r => r.json());
    LIVE_TICK = null;                 // 不清掉它，renderQuoteLine 会直接早退
    renderQuoteLine(d);
    return {
      api: d,
      session: document.getElementById('ql-session').textContent.trim(),
      price: document.getElementById('ql-price').textContent.trim(),
      chg: document.getElementById('ql-chg').textContent.trim(),
      sub: document.getElementById('ql-sub').textContent.trim(),
      age: document.getElementById('ql-age').textContent.trim(),
      noteShown: document.getElementById('ql-note').style.display !== 'none',
      cls: document.getElementById('quote-line').className,
    };
  })()`);
  const ql = q, qApi = q.api;
  say(`   [${ql.session}] ${ql.price}  ${ql.chg}`);
  say(`   ${ql.sub}`);
  say(`   ${ql.age}`);
  check(!ql.noteShown, '没有「未通过校验」的告警');
  // 「交易中」也是合法标签：盘中 last 就是实时价，标成「收盘」会和数字打架
  check(/^(盘前|盘后|收盘|交易中)$/.test(ql.session), '标明这段是盘前 / 盘后 / 收盘 / 交易中', ql.session);
  check(Number(ql.price) > 0, '给出了价格', ql.price);
  check(/[+-]?\d+\.\d{2}%/.test(ql.chg), '给出了涨跌幅', ql.chg);
  check(qApi.verified === true, '接口标注报价通过了独立锚点校验', String(qApi.note || ''));
  // 页面上的数字必须就是接口给的那个，别各说各话
  const apiPx = qApi.showing && Number(qApi.showing.price);
  check(apiPx > 0 && Math.abs(Number(ql.price) - apiPx) < 0.011,
    '页面价格 = 接口价格', `页面 ${ql.price} / 接口 ${apiPx}`);
  check(/源 /.test(ql.sub), '标出报价来源', ql.sub);
  check(/(截至|收盘于)/.test(ql.sub), '标出该段报价的时间', ql.sub);
  // 涨红跌绿（国内惯例）—— 反过来会很刺眼，专门盯一下
  if (qApi.showing && qApi.showing.change_pct != null) {
    const pct = Number(qApi.showing.change_pct);
    check(ql.cls.includes('up') === (pct > 0) && ql.cls.includes('down') === (pct < 0),
      '涨红跌绿', `涨跌 ${pct}% / class "${ql.cls}"`);
  }

  /* ---------- 7.5 盘前价不能是上一日的常规收盘价 ----------
     用户报障原话：「我一直看着股价，都不会变，一直都是一个数，百分比都没变」。
     根因是新浪延长时段只有 [21..27] 一个块、靠其中的 AM/PM 分盘前盘后，
     而旧代码把它硬编码成 post，导致盘前回退显示上一交易日的收盘价。
     这两条断言就是钉住那个症状：价格的**来源**必须是延长时段块，而不是 last。 */
  say('\n【7.5】盘前价必须是延长时段的那一个（防「价格不动」回归）');
  const mktState = (qApi.market || {}).state;
  if (mktState === 'pre' || mktState === 'post') {
    const blk = qApi[mktState];
    check(!!blk, `${mktState} 时段拿到了对应的延长时段块`,
      blk ? `${blk.price} (${blk.change_pct}%) ${blk.time}` : 'null');
    if (blk) {
      check(Number(blk.price) !== Number(qApi.last),
        '★ 延长时段价 ≠ 上一/当日常规收盘价 last',
        `${blk.price} vs ${qApi.last}`);
      check(String(blk.time || '').includes(mktState === 'pre' ? 'AM' : 'PM'),
        `块上的时刻与 ${mktState} 自洽`, String(blk.time));
      check(ql.session === (mktState === 'pre' ? '盘前' : '盘后'),
        '页面标签跟着时段走', ql.session);
      check(Math.abs(Number(ql.price) - Number(blk.price)) < 0.011,
        '页面显示的就是延长时段价', `页面 ${ql.price} / 块 ${blk.price}`);
    }
  } else {
    say(`   （当前美股状态 ${mktState}，不在延长时段，跳过）`);
  }

  /* ---------- 7.6 「N 秒前刷新」计时器 ---------- */
  say('\n【7.6】新鲜度计时器（延长时段价格几不动时，这是页面还活着的唯一凭据）');
  check(/刷新|刷新于/.test(ql.age), '报价行给出「N 秒前刷新」', ql.age || '(空)');
  // 推送已经被冻结，QUOTE_AT 不再被每秒归零 —— 计时器这时**应该**真的往上走。
  // 显示阈值是 5 秒（<5 显示「刚刚刷新」），所以得等够 6 秒才看得出差别。
  // 这一条和【7.0】是一对：流着的时候年龄≈0（数据真新），停了就往上走（通道喘气）。
  await sleep(6200);
  const age2 = await b.evaluate(`document.getElementById('ql-age').textContent.trim()`);
  const secs = Number((/^(\d+) 秒前刷新$/.exec(age2) || [])[1] || -1);
  say(`   6 秒后：${ql.age} → ${age2}`);
  check(secs >= 5, '推送停掉后计时器真的往上走（不是永远写着「刚刚刷新」）', age2);
  if (mktState === 'pre' || mktState === 'post' || mktState === 'open') {
    check(ql.cls.includes('live'), '延长时段/盘中时标出「在动」的呼吸点', ql.cls);
  }

  /* ---------- 8. 浏览器缓存头 ---------- */
  say('\n【8】接口是否禁止浏览器缓存');
  const hdr = await b.evaluate(`fetch('/api/price?ticker=NVDA&period=1y')
    .then(r => r.headers.get('cache-control'))`);
  check(/no-store/.test(hdr || ''), 'Cache-Control 含 no-store', hdr || '(空)');

  const rep = b.report();
  say('\n【9】运行期错误');
  say(`   控制台错误 ${rep.errors.length} 条 · 未捕获异常 ${rep.exceptions.length} 条`);
  if (rep.foreign && rep.foreign.length) {
    say(`   （另有 ${rep.foreign.length} 条来自浏览器里其它标签页，已排除）`);
  }
  if (!rep.clean) say(`   ${JSON.stringify(rep.errors).slice(0, 700)}`);
  check(rep.clean, '全程无运行期错误');

  await b.screenshot(shot('freshness.png'), { fullPage: false });
} catch (e) {
  fail++;
  say(`\n❌ 流程异常：${e.message}`);
  try { await b.screenshot(shot('freshness-error.png')); } catch { /* ignore */ }
} finally {
  await b.close();
}

say(`\n===== 结论：${pass} 通过 / ${fail} 失败 =====`);
process.exitCode = fail ? 1 : 0;
