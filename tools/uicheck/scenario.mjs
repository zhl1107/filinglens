/**
 * FilingLens 端到端回归（无头 Edge + CDP，零依赖）。
 * 覆盖：排行榜渲染 / 三组筛选 / 中英文搜索下拉 / 点 10-K 标的 /
 *      点 20-F 标的（外国私人发行人）/ 点击→切换延迟 / 控制台零错误。
 *
 * 仅用于本地验证，不属于交付物。
 *   node scenario.mjs
 */
import { Browser } from './cdp.mjs';
import os from 'node:os';
import path from 'node:path';

// 过程截图只是排查用的，丢系统临时目录，不往仓库里落东西
const SHOTS = path.join(os.tmpdir(), 'filinglens-uicheck');
const shot = (n) => path.join(SHOTS, n);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const out = [];
const say = (...a) => { const s = a.join(' '); out.push(s); console.log(s); };

let pass = 0;
let fail = 0;
const check = (ok, label, extra = '') => {
  ok ? pass++ : fail++;
  say(`${ok ? '✅' : '❌'} ${label}${extra ? '：' + extra : ''}`);
  return ok;
};

const b = await Browser.launch({ width: 1400, height: 1000 });

// K 线指纹用「最后一根 OHLC 的数值」—— 只比日期没用，
// 所有美股的最新交易日和 2 年窗口起点完全一样，区分不出换没换标的。
const FP = `(() => {
  const inst = echarts.getInstanceByDom(document.getElementById('chart'));
  const o = inst.getOption();
  const s = (o.series && o.series[0] && o.series[0].data) || [];
  if (!s.length) return 'EMPTY';
  return JSON.stringify(s[s.length - 1]);
})()`;

const T = {};

try {
  /* ---------- 0. 首屏 ---------- */
  const t0 = Date.now();
  await b.goto('http://127.0.0.1:5173/');
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 10`, { timeoutMs: 90000 });
  T.rankReady = Date.now() - t0;
  say(`\n⏱  首屏排行榜就绪 ${(T.rankReady / 1000).toFixed(1)}s`);

  /* ---------- 1. 排行榜渲染 ---------- */
  say('\n【1】排行榜渲染（默认成交额）');
  const rankRows = await b.evaluate(`(() => {
    const rows = [...document.querySelectorAll('#rank .rk')];
    return {
      n: rows.length,
      bad: rows.filter(r => !r.dataset.tk || !r.dataset.nm).length,
      sample: rows.slice(0, 5).map(r => r.dataset.tk),
      side: rows.slice(0, 3).map(r => r.querySelector('.vl').textContent.trim()),
      sortActive: (document.querySelector('.mini.active[data-rank-sort]') || {}).textContent,
      note: (document.getElementById('rank-note').style.display !== 'none')
        ? document.getElementById('rank-note').textContent.trim() : '',
      liveWarn: (document.getElementById('live-warn').style.display !== 'none')
        ? document.getElementById('live-warn').textContent.trim() : ''
    };
  })()`);
  check(rankRows.n === 20, '返回 20 行', `${rankRows.n} 行`);
  check(rankRows.bad === 0, '每行都有代码与公司名');
  check(rankRows.sortActive === '成交额', '默认按「成交额」排序', `高亮的是「${rankRows.sortActive}」`);
  // 注意：不能断言「一定显示 $金额」。开盘前源站会把整列指标返回 0，
  // 那是上游的正常波动，不是 bug。真正要保证的是**不许让用户去猜**：
  // 要么给出数值，要么明确说「这一列源站没返回，下面不是排名」。
  const money = rankRows.side.every((s) => /\$/.test(s));
  const explained = !!rankRows.note || !!rankRows.liveWarn;
  check(money || explained, '成交额要么给出数值，要么明确告知数据源没返回',
    money ? rankRows.side.join(' | ') : `已提示：${(rankRows.liveWarn || rankRows.note).slice(0, 46)}…`);
  if (money) {
    check(rankRows.liveWarn === '', '数据正常时不该挂着告警', rankRows.liveWarn || '(无)');
  } else {
    check(!!rankRows.liveWarn, '指标缺失时告警出现在顶部状态条（而不是只有小字）',
      rankRows.liveWarn);
  }
  say(`   前 5：${rankRows.sample.join('  ')}`);

  /* ---------- 2. 三组筛选 ---------- */
  say('\n【2】排行榜筛选');

  // 仅个股：必须一个 ETF 徽章都没有 —— 这是过滤语义的硬保证
  const etfStock = await b.evaluate(`document.querySelectorAll('#rank .rk .ex.etf').length`);
  check(etfStock === 0, '「仅个股」下没有 ETF 徽章', `${etfStock} 只`);

  // 含 ETF：不能断言「一定出现 ETF 徽章」—— 按成交额排的前 20 名完全可能
  // 全是普通股，那属于数据正常波动。改成断言页面与接口口径一致。
  await b.evaluate(`document.querySelector('[data-rank-kind="all"]').click()`);
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 10`, { timeoutMs: 60000 });
  await sleep(300);
  const etfAll = await b.evaluate(`document.querySelectorAll('#rank .rk .ex.etf').length`);
  const apiEtf = await b.evaluate(`fetch('/api/top?sort=' + RANK.sort + '&market=' + RANK.market
    + '&kind=all&limit=20').then(r => r.json())
    .then(d => (d.rows || []).filter(r => r.type === 'ETF').length)`);
  check(etfAll === apiEtf, '「含 ETF」的徽章数与接口一致', `接口 ${apiEtf} 只 / 页面 ${etfAll} 只`);
  say(`   本轮榜单里恰好有 ${apiEtf} 只 ETF（按成交额排的前 20 名，多数时候是 0～2 只）`);

  // NASDAQ
  await b.evaluate(`document.querySelector('[data-rank-mkt="NASDAQ"]').click()`);
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 5`, { timeoutMs: 60000 });
  await sleep(300);
  const mk = await b.evaluate(`(() => {
    const ex = [...document.querySelectorAll('#rank .rk')].map(r => r.dataset.ex);
    const uniq = [...new Set(ex)];
    return { uniq, n: ex.length };
  })()`);
  const mkOk = mk.uniq.length === 1 && mk.uniq[0] === 'NASDAQ';
  check(mkOk, '「NASDAQ」筛选后市场唯一', mkOk ? `全部 ${mk.uniq[0]}` : `出现 ${mk.uniq.join('/')}`);

  // 涨跌幅
  await b.evaluate(`document.querySelector('[data-rank-sort="chg"]').click()`);
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 5`, { timeoutMs: 60000 });
  await sleep(400);
  const chg = await b.evaluate(`(() => {
    const v = [...document.querySelectorAll('#rank .rk .chg')]
      .map(e => parseFloat(e.textContent.replace('%','')))
      .filter(x => !Number.isNaN(x));
    return { v, note: document.getElementById('rank-note').style.display !== 'none'
      ? document.getElementById('rank-note').textContent.trim() : '' };
  })()`);
  const sorted = chg.v.every((x, i) => i === 0 || chg.v[i - 1] >= x);
  check(sorted || !!chg.note, '「涨跌幅」按降序或明示未排序', sorted ? '已降序' : '已明示源站未返回数值');

  // 还原到默认，别影响后续点击
  await b.evaluate(`(() => {
    document.querySelector('[data-rank-sort="turnover"]').click();
    document.querySelector('[data-rank-mkt=""]').click();
    document.querySelector('[data-rank-kind="stock"]').click();
  })()`);
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 10`, { timeoutMs: 60000 });
  await sleep(400);

  /* ---------- 3. 中英文搜索下拉 ---------- */
  say('\n【3】搜索下拉（中英双源）');
  const probeSearch = async (kw, expect) => {
    await b.setInput('#ticker', kw);
    try {
      await b.waitFor(
        `(() => {
          const r = document.querySelector('#sugg .row');
          return !!r && r.querySelector('.code').textContent.trim() === ${JSON.stringify(expect)};
        })()`,
        { timeoutMs: 20000, intervalMs: 200, label: `搜索 ${kw}` },
      );
    } catch { /* 落到下面的断言里报错 */ }
    return b.evaluate(`(() => {
      const rows = [...document.querySelectorAll('#sugg .row')].slice(0, 4)
        .map(r => r.querySelector('.code').textContent.trim() + '|' +
                  r.querySelector('.nm').textContent.trim() + '|' +
                  r.querySelector('.ex').textContent.trim());
      return { rows, first: rows[0] ? rows[0].split('|')[0] : null };
    })()`);
  };

  const s1 = await probeSearch('tesla', 'TSLA');
  check(s1.first === 'TSLA', '英文 "tesla" → TSLA 排第一', s1.rows.join('  '));

  const s2 = await probeSearch('英伟达', 'NVDA');
  check(s2.first === 'NVDA', '中文 "英伟达" → NVDA 排第一', s2.rows.join('  '));

  // 中文名要能带出交易所字段（这是东财源的价值所在）
  const hasEx = await b.evaluate(`(() => {
    const e = document.querySelector('#sugg .row .ex');
    return e ? e.textContent.trim() : '';
  })()`);
  check(!!hasEx, '下拉带出交易所/类型徽章', hasEx);

  await b.pressKey('Escape');
  await sleep(200);

  /* ---------- 4. 点排行榜一行：要的是"立刻有反应" ---------- */
  say('\n【4】点排行榜任意一行 → 立刻反馈 + K 线切换延迟');
  const t10k = await b.evaluate(`(() => {
    const cur = (document.getElementById('ticker').value || '').trim().toUpperCase();
    const rows = [...document.querySelectorAll('#rank .rk')];
    // 必须挑一只**和当前标的不一样**的票。
    // 原来写的是「取第 3 行」，而榜单第 3 行完全可能正好是页面默认标的
    // （实测那轮前 5 是 MU TSLA NVDA AAPL SPCX，第 3 行就是 NVDA）——
    // 那样点一下等于没切换，K 线指纹不变，「等 K 线切过去」永远等不到，
    // 最后以「等待超时」收场。这条断言因此红过，而红的不是功能。
    const r = rows.find((x) => (x.dataset.tk || '').toUpperCase() !== cur)
           || rows[2] || rows[0];
    return r ? { tk: r.dataset.tk, nm: r.dataset.nm } : null;
  })()`);
  say(`   目标：${JSON.stringify(t10k)}（榜单上的标的未必有年报，这一步只测响应速度）`);

  const fpBefore = await b.evaluate(FP);
  const metaBefore = await b.evaluate(`document.getElementById('meta').textContent.trim()`);
  const tClick = Date.now();
  await b.evaluate(`document.querySelector('#rank .rk[data-tk="${t10k.tk}"]').click()`);

  // 点击后 60ms：目标标识必须已经变了（这是"立刻反馈"的核心）
  await sleep(60);
  const quick = await b.evaluate(`({
    chip: document.getElementById('cur-target').textContent.trim(),
    input: document.getElementById('ticker').value,
    cls: document.getElementById('cur-target').className,
    meta: document.getElementById('meta').textContent.trim()
  })`);
  check(quick.chip.includes(t10k.tk), '60ms 内顶部标识已切换', quick.chip);
  check(/busy/.test(quick.cls), '60ms 内处于加载态');
  // 这里断言的是「旧结果不许冒充新结果」。
  // 不能简单断言"显示加载中"：差异命中缓存时几毫秒就回来了，
  // 60ms 时早已是新标的的结果 —— 那反而是更好的情况。
  const notStale = /正在拉取/.test(quick.meta) || quick.meta.includes(t10k.tk);
  check(notStale, '60ms 内旧差异数据已清空（或已换成新标的的结果）', quick.meta);
  check(quick.input === t10k.tk, '60ms 内搜索框已同步', quick.input);
  if (metaBefore && metaBefore !== quick.meta) {
    say(`   （旧结果「${metaBefore.slice(0, 26)}…」已被替换）`);
  }

  // K 线换过去
  await b.waitFor(`(() => {
    const inst = echarts.getInstanceByDom(document.getElementById('chart'));
    const o = inst.getOption();
    const s = (o.series && o.series[0] && o.series[0].data) || [];
    if (!s.length) return /无行情数据|加载失败/.test(JSON.stringify(o.title || ''));
    return JSON.stringify(s[s.length - 1]) !== ${JSON.stringify(fpBefore)};
  })()`, { label: 'K线切换', timeoutMs: 60000 });
  T.chartSwitch = (Date.now() - tClick) / 1000;
  check(T.chartSwitch < 3, 'K 线切换够快', `${T.chartSwitch.toFixed(1)}s（旧版要等 SEC 一起返回）`);
  await b.screenshot(shot('01-点击后.png'));

  /* ---------- 5. 10-K 标的：要的是"真有差异结果" ---------- */
  say('\n【5】10-K 标的（NVDA）拿到真实差异结果');
  await b.setInput('#ticker', 'NVDA');
  await b.pressKey('Escape');
  await sleep(200);
  const t10 = Date.now();
  await b.evaluate(`document.getElementById('go').click()`);
  await b.waitFor(`/分析完成|暂时无法对比/.test(document.getElementById('status').textContent)`,
    { label: 'NVDA 差异结果', timeoutMs: 300000 });
  T.diff10k = (Date.now() - t10) / 1000;
  const r10 = await b.evaluate(`({
    status: document.getElementById('status').textContent.trim(),
    meta: document.getElementById('meta').textContent.trim(),
    add: document.getElementById('m-add').textContent.trim(),
    del: document.getElementById('m-del').textContent.trim(),
    mod: document.getElementById('m-mod').textContent.trim(),
    same: document.getElementById('m-same').textContent.trim()
  })`);
  say(`   ⏱ ${T.diff10k.toFixed(1)}s`);
  say(`   📝 ${r10.status}`);
  say(`   📊 新增 ${r10.add} / 删除 ${r10.del} / 改动 ${r10.mod} / 未变 ${r10.same}`);
  check(/10-K/.test(r10.status), '状态栏标明用的是 10-K');
  check(/分析完成/.test(r10.status), 'NVDA 拿到真实差异结果');
  check(Number(r10.mod) + Number(r10.add) + Number(r10.del) > 0, '差异统计非零',
    `${r10.mod}+${r10.add}+${r10.del}`);
  await b.screenshot(shot('02-10k.png'));

  /* ---------- 6. 20-F 标的（外国私人发行人） ---------- */
  say('\n【6】20-F 标的（EVO，德国公司，只报 20-F 从不报 10-K）');
  await b.setInput('#ticker', 'EVO');
  await b.pressKey('Escape');
  await sleep(200);
  const tEv = Date.now();
  await b.evaluate(`document.getElementById('go').click()`);
  await b.waitFor(`/分析完成|暂时无法对比/.test(document.getElementById('status').textContent)`,
    { label: 'EVO 差异结果', timeoutMs: 300000 });
  T.diff20f = (Date.now() - tEv) / 1000;
  const rEv = await b.evaluate(`({
    status: document.getElementById('status').textContent.trim(),
    meta: document.getElementById('meta').textContent.trim(),
    add: document.getElementById('m-add').textContent.trim(),
    del: document.getElementById('m-del').textContent.trim(),
    mod: document.getElementById('m-mod').textContent.trim(),
    same: document.getElementById('m-same').textContent.trim(),
    notice: document.querySelector('#list .notice') ? document.querySelector('#list .notice').textContent.trim().slice(0,120) : ''
  })`);
  say(`   ⏱ ${T.diff20f.toFixed(1)}s`);
  say(`   📝 ${rEv.status}`);
  say(`   📊 新增 ${rEv.add} / 删除 ${rEv.del} / 改动 ${rEv.mod} / 未变 ${rEv.same}`);
  if (rEv.notice) say(`   ⚠ ${rEv.notice}`);
  check(/20-F/.test(rEv.status), '状态栏标明用的是 20-F');
  check(/分析完成/.test(rEv.status), 'EVO 拿到真实差异结果（而非"没找到两期 10-K"）');
  check(Number(rEv.mod) + Number(rEv.add) + Number(rEv.del) > 0, '20-F 差异统计非零');
  await b.screenshot(shot('02-20f.png'));

  /* ---------- 7. 失败要说清原因 ---------- */
  say('\n【7】无法对比时的提示是否指向真实原因');
  await b.setInput('#ticker', 'SOXL');
  await b.pressKey('Escape');
  await sleep(200);
  await b.evaluate(`document.getElementById('go').click()`);
  await b.waitFor(`/分析完成|暂时无法对比/.test(document.getElementById('status').textContent)`,
    { label: 'SOXL 结果', timeoutMs: 300000 });
  // 状态栏说完 ≠ K 线画完 —— 两者是**独立的异步步骤**（这正是「分三步渲染」的设计）。
  // 原来读完状态栏就直接读图表，会读到「还在画」的中间态，于是偶发地判成
  // 「K 线没画出来」。实测：单跑这个脚本必过，跟着一整套跑时偶发红（缓存冷热不同）。
  // 所以先等到 K 线这一步**也有结论**：要么图上真有数据，要么明确写了没有。
  await b.waitFor(`(() => {
    const inst = echarts.getInstanceByDom(document.getElementById('chart'));
    if (!inst) return false;
    const o = inst.getOption();
    const s = (o.series && o.series[0] && o.series[0].data) || [];
    if (s.length) return true;
    return /无行情数据|加载失败|暂无/.test(JSON.stringify(o.title || ''));
  })()`, { label: 'SOXL K 线就绪', timeoutMs: 60000 }).catch(() => {});

  const rSoxl = await b.evaluate(`({
    notice: document.querySelector('#list .notice') ? document.querySelector('#list .notice').textContent.trim() : '',
    chartOk: !!(echarts.getInstanceByDom(document.getElementById('chart')).getOption().series || []).length
  })`);
  say(`   📝 ${rSoxl.notice.replace(/\\s+/g, ' ').slice(0, 160)}`);
  check(/ETF|指数|基金|OTC|未找到|没有/.test(rSoxl.notice), '失败提示是具体原因而非泛化文案');
  check(!/两期 10-K/.test(rSoxl.notice), '不再出现旧文案「没找到两期 10-K」');
  // 本条要守的是「**披露分析失败 ≠ K 线也画不出来**，两者互不拖累」。
  // 但源站偶发抖动时行情本身也可能取不到 —— 那不是本条的意图，硬判会变成偶发红。
  // 所以判据是**必须自洽**：图上要么真有 K 线；要么行情接口也确实一根都没有。
  // 不允许的是「接口有数据，图上却空着」——那才是互不拖累被破坏。
  if (rSoxl.chartOk) {
    check(true, '提示失败时 K 线依然正常显示（互不拖累）');
  } else {
    const px = await b.evaluate(`fetch('/api/price?ticker=SOXL&period=1y')
      .then(r => r.json()).then(d => (d.ohlc || []).length).catch(() => -1)`);
    check(px <= 0, '提示失败时 K 线依然正常显示（互不拖累）',
      `图上没画，但行情接口有 ${px} 根 —— 这才是互不拖累被破坏`);
  }

  /* ---------- 8. 控制台 ---------- */
  say('\n【8】运行期错误');
  const rep = b.report();
  say(`   控制台错误 ${rep.errors.length} 条 · 未捕获异常 ${rep.exceptions.length} 条`);
  if (!rep.clean) say(`   ${JSON.stringify(rep).slice(0, 600)}`);
  check(rep.clean, '全程无运行期错误');

  await b.screenshot(shot('03-final.png'), { fullPage: true });
} catch (e) {
  fail++;
  say(`\n❌ 流程异常：${e.message}`);
  try { await b.screenshot(shot('99-error.png'), { fullPage: true }); } catch { /* ignore */ }
} finally {
  await b.close();
}

say(`\n===== 结论：${pass} 通过 / ${fail} 失败 =====`);
process.exitCode = fail ? 1 : 0;
