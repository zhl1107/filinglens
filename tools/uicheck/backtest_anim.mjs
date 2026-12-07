/**
 * 回测面板「可搜索选股 + 逐日动画」的专项验证（不需要浏览器）。
 *
 * 为什么单独写：动画这类东西最容易「看着在动、其实数字是假的」——
 * 前端如果自己插值/复利推算，演出来的曲线和最终结果就对不上。
 * 所以这里重点验三件事：
 *   1. 搜索能把中文名解析成**真实代码**（而不是回显名字）
 *   2. 播放使用的每一帧 `bookValue[i]` 都来自后端，且末帧 === 最终结果
 *   3. 帧数够多，动画才有「很久」的观感（一两分钟）
 *
 * 跑法：node tools/uicheck/backtest_anim.mjs http://127.0.0.1:5173
 */
const BASE = process.argv[2] || 'http://127.0.0.1:5173';
let pass = 0, fail = 0;
function check(ok, label, extra) {
  if (ok) { pass++; console.log('  ok   ' + label); }
  else { fail++; console.log('  FAIL ' + label + (extra ? '  ← ' + extra : '')); }
}
async function post(path, body) {
  const r = await fetch(BASE + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}
async function search(q) {
  const r = await fetch(BASE + '/api/backtest/resolve?q=' + encodeURIComponent(q));
  return r.json();
}

console.log('\n【1】可搜索选股：中文名必须解析成真实代码');
const cases = [
  ['英伟达', 'NVDA'], ['美光', 'MU'], ['苹果', 'AAPL'],
  ['茅台', 'sh600519'], ['长鑫科技', 'sh688825'], ['兆易创新', 'sh603986'],
  ['沪深300', 'sh000300'], ['纳指100', 'QQQ'],
];
for (const [q, want] of cases) {
  const d = await search(q);
  const first = (d.results || [])[0] || {};
  check(first.code === want, `「${q}」→ ${want}`, `实际 ${first.code}`);
  // 关键：code 不能等于查询词，否则等于没解析（曾出现「英伟达=英伟达」）
  check(first.code !== q, `「${q}」的代码不是名字回显`, first.code);
}
const dup = await search('沪深300');
const codes = (dup.results || []).map((r) => r.code);
check(new Set(codes).size === codes.length, '搜索结果无重复项', JSON.stringify(codes));

console.log('\n【2】动画数据：帧数足够、末帧等于最终结果');
const cmp = await post('/api/backtest/compare', {
  codes: ['NVDA', 'MU'], amount: 1000000, start: '2016-09', end: '2026-10', mode: 'lump',
});
check(cmp.ok === true, '对比接口 ok', JSON.stringify(cmp.error));
check((cmp.series || []).length === 2, '返回两条序列', String((cmp.series || []).length));
for (const s of cmp.series || []) {
  const n = s.dates.length;
  check(n > 2000, `${s.ticker} 帧数 > 2000（动画才「够久」）`, String(n));
  check((s.bookValue || []).length === n, `${s.ticker} bookValue 与 dates 等长`,
        `${(s.bookValue || []).length} vs ${n}`);
  check(s.bookValue[0] === 1000000, `${s.ticker} 首帧 = 投入成本`, String(s.bookValue[0]));
  const last = s.bookValue[n - 1];
  check(Math.abs(last - s.value) < 1, `${s.ticker} 末帧 === 最终市值`,
        `${last} vs ${s.value}`);
  check(s.maxDrawdown && s.maxDrawdown.pct < 0, `${s.ticker} 有最大回撤`,
        JSON.stringify(s.maxDrawdown));
}

console.log('\n【3】播放时长换算：2500 帧在 1x 下约 75 秒（符合「一两分钟」）');
// 与 index.html 的 btPlay() 保持**逐字一致**的换算：
// ticksTarget 用 round，step 用 floor。用 ceil 会把步长抬高一倍、
// 播放只有 42 秒（踩过一次），所以这里也按 floor 算。
const frames = (cmp.series[0].dates || []).length;
const ticksTarget = Math.max(1, Math.round(75000 / 33));
const step = Math.max(1, Math.floor(frames / ticksTarget));
const ticks = Math.ceil(frames / step);
const seconds = (ticks * 33) / 1000;
check(seconds > 70 && seconds < 110, `1x 播放约 ${seconds.toFixed(0)} 秒`,
      `${ticks} 次 tick × 33ms，step=${step}`);
check(step >= 1, '步长至少为 1（不会倒着走）', `step=${step}`);
// 跳帧只在**帧数远超目标 tick 数**时才发生（例如 30 年的日线 ≈ 7500 帧）。
// 2546 帧恰好接近 75 秒 × 30fps 的 2273 个 tick，这一步不需要跳 ——
// 原先断言 `step > 1` 是错的：它把「某个特定标的的帧数」当成了普适性质。
const longFrames = 7600;   // 约 30 年日线
const longStep = Math.max(1, Math.floor(longFrames / ticksTarget));
check(longStep > 1, '超长区间（约 7600 帧）会自动跳帧，仍控制在 75 秒内',
      `step=${longStep} → ${((Math.ceil(longFrames / longStep) * 33) / 1000).toFixed(0)} 秒`);
// 2x / 4x 应当显著更快
const step2 = Math.max(1, Math.floor(frames / Math.round(75000 / 2 / 33)));
const sec2 = (Math.ceil(frames / step2) * 33) / 1000;
check(sec2 < 50, `2x 播放约 ${sec2.toFixed(0)} 秒（明显快于 1x）`, String(step2));

console.log('\n【4】单只定投：账面总额与累计投入都能播放');
const dca = await post('/api/backtest', {
  codes: ['QQQ'], amount: 2000, start: '2016-09', end: '2026-10', mode: 'dca',
});
check(dca.ok === true, '定投接口 ok', JSON.stringify(dca.error));
check((dca.bookValue || []).length === (dca.curveDates || []).length,
      'bookValue 与 curveDates 等长');
check((dca.investedSeries || []).length === (dca.bookValue || []).length,
      '累计投入序列等长（画第二条线用）');
check(dca.investedSeries[dca.investedSeries.length - 1] > dca.investedSeries[0],
      '定投的累计投入随时间增长');
check(Math.abs(dca.bookValue[dca.bookValue.length - 1] - dca.value) < 1,
      '末帧 === 最终市值', `${dca.bookValue[dca.bookValue.length - 1]} vs ${dca.value}`);

console.log('\n【5】数据源按标的择优：东财干净就用东财，新浪有空洞才退回');
// 实测背景（2026-10-20）：QQQ 在新浪缺 2004-12-31~2011-04-26 共 2307 天，
// 但东财有 6483 根覆盖 2001 年至今、零负价 —— 原先全局只用新浪，
// 于是「QQQ 从 2005 年定投」直接报「数据缺失」，而数据其实拿得到。
const qqq = await post('/api/backtest', {
  codes: ['QQQ'], amount: 2000, start: '2005-05', end: '2026-10', mode: 'dca',
});
check(qqq.ok === true, 'QQQ 从 2005-05 定投能算（不再报数据缺失）', JSON.stringify(qqq.error));
if (qqq.ok) {
  check(qqq.start <= '2005-06-01', '起点确实在 2005 年（没被推后）', qqq.start);
  check(/东方财富/.test(qqq.source || ''), 'QQQ 选用了东财前复权源', qqq.source);
  check(qqq.buy_count > 240, '定投期数合理（>240 个月）', String(qqq.buy_count));
  check(qqq.cagr_pct > 5 && qqq.cagr_pct < 20, '年化在合理区间（5%~20%）',
        `${qqq.cagr_pct}%`);
}

console.log('\n【6】起点落在空洞里：要给出可一键采用的替代起点');
// AAPL 在新浪/东财两边的早期段都不可用（东财只有 2010 年后），
// 所以从 2005 年起算必须失败 —— 但**不能说一句「不行」就完**，
// 要返回 `suggest_start`，让页面能做成一键修复。
const gap = await post('/api/backtest', {
  codes: ['AAPL'], amount: 100000, start: '2005-01', end: '2026-10', mode: 'lump',
});
if (gap.ok) {
  check(true, 'AAPL 从 2005 年起算可用（源已补齐）', gap.start);
} else {
  check(/没有行情/.test(gap.error || ''), '如实说明是数据缺失而不是代码错', gap.error);
  check(!!gap.suggest_start, '返回 suggest_start 供一键采用', String(gap.suggest_start));
  check(/^\d{4}-\d{2}-\d{2}$/.test(gap.suggest_start || ''),
        '建议起点是合法日期', String(gap.suggest_start));
}

console.log('\n【7】统一人民币口径（给国内用户用）');
// 产品决定：回测面板一律用人民币显示，美股也要折成 ¥。
// 这里钉三件事：币种标 CNY、金额是人民币量级、说明里讲清「不含汇率波动」。
const usOnly = await post('/api/backtest', {
  codes: ['QQQ'], amount: 100000, start: '2016-09', end: '2026-10', mode: 'lump',
});
check(usOnly.ok === true, '美股单只测算 ok', JSON.stringify(usOnly.error));
check(usOnly.currency === 'CNY', '显示的币种是人民币', String(usOnly.currency));
check(usOnly.quote_currency === 'USD', '同时如实记录原始计价币种是美元',
      String(usOnly.quote_currency));
// 10 万人民币买 QQQ，涨幅 515% → 期末约 61.5 万人民币。
// 如果误当美元本金，期末会是 ~400 万（多 6.7 倍），这个断言能抓住。
check(usOnly.value < 2000000,
      '期末金额是人民币量级（没有把本金当美元）', String(usOnly.value));
check(Math.abs(usOnly.value / usOnly.invested - 1) * 100 - usOnly.return_pct < 1,
      '期末/投入 与 收益率自洽',
      `${usOnly.value}/${usOnly.invested} vs ${usOnly.return_pct}%`);
check(/汇率/.test((usOnly.cny_view || {}).note || '') &&
      /不含/.test((usOnly.cny_view || {}).note || ''),
      '说明里讲清「收益率不含汇率波动」', (usOnly.cny_view || {}).note);

const aVsUs = await post('/api/backtest/compare', {
  codes: ['MU', '603986'], amount: 200000, start: '2026-01', end: '2026-10', mode: 'lump',
});
check(aVsUs.ok === true, '混币种对比 ok', JSON.stringify(aVsUs.error));
check((aVsUs.series || []).every((s) => s.currency === 'CNY'),
      '对比里每条线都用人民币', JSON.stringify((aVsUs.series || []).map((s) => s.currency)));
check(aVsUs.same_currency === false,
      '仍如实标识「原始币种不同」（只是显示统一了）', String(aVsUs.same_currency));

console.log('\n【8】标的标题必须能看出是哪家公司（只给代码等于没写）');
// 用户原话：「标的这个名字看不出来是哪个股票，尤其是a股」。
// 只显示 sz000651，读图的人根本不知道是格力电器。
const named = await post('/api/backtest/compare', {
  codes: ['AVGO', 'sz000651'], amount: 10000, start: '2016-09', end: '2026-10', mode: 'lump',
});
check(named.ok === true, '对比 ok', JSON.stringify(named.error));
for (const s of named.series || []) {
  check(!!s.name && s.name.length > 0, `${s.ticker} 带中文名`, String(s.name));
  check(/（.+）$/.test(s.label || ''), `${s.ticker} 的标题是「名称（代码）」格式`, s.label);
}
const gl = (named.series || []).find((s) => /000651/.test(s.ticker)) || {};
check(gl.label === '格力电器（000651）',
      'A 股标题用「格力电器（000651）」，不带 sz 前缀', gl.label);
const av = (named.series || []).find((s) => s.ticker === 'AVGO') || {};
check(av.label === '博通（AVGO）', '美股标题是「博通（AVGO）」', av.label);

console.log('\n【9】投入金额不能被汇率放大（两只都必须是 ¥1.00 万）');
// 用户反馈：投入填 10000，博通却显示「投入 ¥6.68 万」—— 正好是 10000 × 6.679。
// 这是「本金被当成美元又乘了一次汇率」的典型症状。后端已修正，这里钉死。
for (const s of named.series || []) {
  check(s.invested === 10000, `${s.ticker} 的投入仍是 10000 元`, String(s.invested));
  check(Math.abs(s.invested / 10000 - 1) < 1e-9,
        `${s.ticker} 投入换算成「万」正好 1.00 万`, String(s.invested / 10000));
}

console.log('\n【10】起点对某只不成立时：自动对齐到「双方都能用的最早日期」');
// 用户反馈（截图）：选 2006-02 对比 NVDA / MU，只回一句「能取到行情的标的不足两只」。
// 但那两只其实都能算 —— NVDA 缺 2004-12-31~2009-09-16、MU 最早 2009-12-30，
// 起点挪到 2009-12-30 就行。直接报错等于白白让用户重选。
const aligned = await post('/api/backtest/compare', {
  codes: ['NVDA', 'MU'], amount: 100000, start: '2006-02', end: '2026-10', mode: 'lump',
});
check(aligned.ok === true, '选 2006-02 也能算出来（不再直接报错）',
      JSON.stringify(aligned.error));
if (aligned.ok) {
  check(aligned.start >= '2009-09-16', '起点被挪到了可用区间', String(aligned.start));
  check(!!aligned.start_note && /2006/.test(aligned.start_note),
        '如实说明「你选的 2006 为什么变成别的日期」', String(aligned.start_note));
  check((aligned.series || []).length === 2, '两只都返回了曲线',
        String((aligned.series || []).length));
}

console.log('\n【11】硬失败（代码不存在）不能被「换个日期」掩盖');
const hard = await post('/api/backtest/compare', {
  codes: ['ZZZZQQ', 'MU'], amount: 100000, start: '2016-09', end: '2026-10', mode: 'lump',
});
check(hard.ok === false, '不存在的代码仍然报错', JSON.stringify(hard.error));
check(/ZZZZQQ/.test(hard.error || ''), '错误信息点名是哪只不行', String(hard.error));
check(hard.suggest_start == null, '这种失败不给「改用某日期」的虚假建议',
      String(hard.suggest_start));

console.log('\n' + '='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
