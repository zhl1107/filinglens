/**
 * 无浏览器条件下的前端渲染验证。
 *
 * 为什么需要这个：本机沙箱起不来 Edge（mojo 通道拒绝访问），
 * `tools/uicheck/backtest.mjs` 跑不了。但「页面渲染对不对」不能因此就不验 ——
 * 这里把页面里那几个纯函数（格式化 / 归类 / 表格生成）原样抄过来，
 * 用**真实接口返回的数据**跑一遍，断言输出里该有的字确实出现了。
 *
 * 它替代不了真实浏览器（截不到图、验不了布局），但它能抓住
 * 「某个字段名写错 → 表格单元格渲染成 undefined」这一类最典型的错。
 *
 * 跑法：node tools/uicheck/backtest_render.mjs http://127.0.0.1:5180
 */

const BASE = process.argv[2] || 'http://127.0.0.1:5173';

let pass = 0, fail = 0;
function check(ok, label, extra) {
  if (ok) { pass++; console.log('  ok   ' + label); }
  else { fail++; console.log('  FAIL ' + label + (extra ? '  ← ' + extra : '')); }
}

/* ---- 从 index.html 抄来的纯函数（保持逐字一致）---- */
function btFmtMoney(v, cur) {
  if (v == null || isNaN(v)) return '—';
  const unit = cur === 'USD' ? '$' : '¥';
  const abs = Math.abs(v);
  const s = abs >= 1e8 ? (abs / 1e8).toFixed(2) + ' 亿'
          : abs >= 1e4 ? (abs / 1e4).toFixed(2) + ' 万'
          : abs.toFixed(2);
  return (v < 0 ? '-' : '') + unit + s;
}
function btFmtPct(v) {
  if (v == null || isNaN(v)) return '—';
  return (v > 0 ? '+' : '') + v.toFixed(2) + '%';
}
function btCls(v) {
  if (v == null || isNaN(v) || v === 0) return '';
  return v > 0 ? 'pos' : 'neg';
}

/* ---- 抄自 btRenderCompare 的表格生成 ---- */
function compareTable(d) {
  const rows = (d.rows || []).filter((r) => r.ok);
  return rows.map((r) => ({
    ticker: r.ticker,
    invested: btFmtMoney(r.invested, r.currency),
    value: btFmtMoney(r.value, r.currency),
    profit: btFmtMoney(r.profit, r.currency),
    ret: btFmtPct(r.return_pct),
    cls: btCls(r.return_pct),
    mult: r.multiple == null ? '—' : r.multiple.toFixed(2) + 'x',
    source: r.source,
  }));
}

async function post(path, body) {
  const r = await fetch(BASE + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}

console.log('\n【1】对比渲染（美股 + A 股混币种）');
const cmp = await post('/api/backtest/compare', {
  codes: ['MU', '603986'], amount: 200000, start: '2026-01', end: '2026-10', mode: 'lump',
});
check(cmp.ok === true, '接口返回 ok', JSON.stringify(cmp.error));
check(cmp.include_dividends === false, '明确声明未计分红（页面据此标注）');
check(cmp.same_currency === false, '混币种被识别（页面要提示已排除汇率）');
check(cmp.gap_pct != null && cmp.gap_pct > 0, '有「多赚的百分点」', String(cmp.gap_pct));

const tbl = compareTable(cmp);
check(tbl.length === 2, '表格两行', JSON.stringify(tbl.length));
for (const row of tbl) {
  check(!/undefined|NaN/.test(JSON.stringify(row)), `${row.ticker} 无 undefined/NaN`,
        JSON.stringify(row));
  check(/^[¥$]/.test(row.value), `${row.ticker} 金额带币种符号`, row.value);
  check(/[+-]?\d+\.\d\d%/.test(row.ret), `${row.ticker} 涨幅格式正确`, row.ret);
}
check(tbl[0].source.length > 0, '数据源列非空', tbl[0].source);
console.log('   表格预览:', JSON.stringify(tbl, null, 0).slice(0, 300));

console.log('\n【2】单只定投渲染（指数 2005 年至今）');
const one = await post('/api/backtest', {
  codes: ['000300'], amount: 2000, start: '2005-01', end: '2026-10', mode: 'dca',
});
check(one.ok === true, '接口返回 ok', JSON.stringify(one.error));
check(one.dca_ledger && one.dca_ledger.length > 100, '有累计投入/市值的流水（画两条线）',
      String(one.dca_ledger && one.dca_ledger.length));
check(one.curveDates && one.curveDates.length === one.curve.length,
      'curveDates 与 curve 等长（否则 x 轴会错位）',
      `${one.curveDates?.length} vs ${one.curve?.length}`);
check(one.worst_drawdown_point != null, '给出定投中途最差时点',
      JSON.stringify(one.worst_drawdown_point));
check(one.buy_count > 200, '定投次数合理（>200 月）', String(one.buy_count));
check(btFmtMoney(one.value, one.currency).startsWith('¥'), 'A 股用人民币符号',
      btFmtMoney(one.value, one.currency));
console.log('   头部预览: 累计投入 ' + btFmtMoney(one.invested, one.currency)
          + ' → 期末 ' + btFmtMoney(one.value, one.currency)
          + '，年化 ' + btFmtPct(one.cagr_pct));

console.log('\n【3】失败路径必须可读，不能是空白或 undefined');
// 这条**不能**拿某个具体标的的空洞来断言 —— 数据源在变。
// 2026-10-20 实测：QQQ 改用东财源后完整覆盖 2001 年至今（6483 根），
// 原先「QQQ 缺 6 年」的断言当场过时。所以改成测**规则本身**：
// 请求一个早于任何数据覆盖的起点，必须得到可读的错误，或可读的「起点已调整」说明；
// 绝不能静默返回一个与请求不符、又不加解释的结果。
const early = await post('/api/backtest', {
  codes: ['QQQ'], amount: 2000, start: '1980-01', end: '2026-10', mode: 'dca',
});
const explained = early.ok === false
  ? /没有行情|无法从|没有足够行情/.test(early.error || '')
  : (early.start_adjusted != null || (early.warnings || []).length > 0);
check(explained, '起点早于数据覆盖时：报错或显式说明起点被调整（不静默截短）',
      JSON.stringify({ ok: early.ok, start: early.start, error: early.error,
                       adj: early.start_adjusted }));
if (early.ok) {
  check(early.start !== '1980-01-01', '按首日计算时，实际起点确实不是请求的 1980',
        early.start);
}

const amb = await post('/api/backtest', { codes: ['000001'], amount: 1000, start: '2020-01', end: '2026-10' });
check(amb.ok === false && /歧义/.test(amb.error || ''), '有歧义的代码拒绝猜测', amb.error);

const neg = await post('/api/backtest', { codes: ['MU'], amount: -5, start: '2026-01', end: '2026-10' });
check(neg.ok === false, '负数金额被拒绝', JSON.stringify(neg.error));

const badDate = await post('/api/backtest', { codes: ['MU'], amount: 1000, start: '2026-10', end: '2026-01' });
check(badDate.ok === false && /晚于/.test(badDate.error || ''), '起止时间倒置被拒绝', badDate.error);

const missing = await post('/api/backtest', { codes: ['ZZZZQQ'], amount: 1000, start: '2026-01', end: '2026-10' });
check(missing.ok === false && (missing.error || '').length > 0, '不存在的代码给出可读错误', missing.error);

console.log('\n' + '='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
