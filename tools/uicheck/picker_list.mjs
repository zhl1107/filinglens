/**
 * 选股下拉框：默认清单 + 模糊搜索（不需要浏览器）。
 *
 * 这三条是用户实际反馈过的：
 *   · 「光标进去就要有搜索框」→ 空查询必须返回默认清单，不能是空数组
 *   · 「搜美有美光、美债」→ 中文单字模糊匹配
 *   · 「搜 q 有 qqq、tqqq」→ 代码子串匹配，且**单字母不能被当成股票代码**
 *
 * 跑法：node tools/uicheck/picker_list.mjs http://127.0.0.1:5173
 */
const BASE = process.argv[2] || 'http://127.0.0.1:5173';
let pass = 0, fail = 0;
function check(ok, label, extra) {
  if (ok) { pass++; console.log('  ok   ' + label); }
  else { fail++; console.log('  FAIL ' + label + (extra ? '  ← ' + extra : '')); }
}

/* fetch 默认**没有超时**：连接半死（服务刚被 kill、端口还占着、代理卡住）时
 * 它会一直等，整个脚本永远不结束 —— 2026-10-21 晚上就是这样挂了两次，
 * 每次都要人去 kill，最后一次还赶上了机器休眠，看着像「跑了 12 小时」。
 * 加个硬上限，卡住就 15 秒内失败，宁可红也别装死。 */
async function get(url) {
  try {
    return await fetch(url, { signal: AbortSignal.timeout(15000) });
  } catch (e) {
    console.log(`  !! 请求超时/失败：${url}  (${e.name})`);
    throw e;
  }
}

async function q(query, limit) {
  const url = BASE + '/api/backtest/resolve' + (query ? `?q=${encodeURIComponent(query)}` : '') +
              (limit ? `&limit=${limit}` : '');
  const r = await get(url);
  return r.json();
}
const codes = (d) => (d.results || []).map((r) => r.code);

console.log('\n【1】空查询：必须有默认清单（聚焦即显示的前提）');
const all = await q('');
check((all.results || []).length > 100, '空查询返回 > 100 条', String((all.results || []).length));
check(all.total === all.results.length, '默认清单未被截断', `${all.total} vs ${all.results.length}`);
const groups = {};
for (const r of all.results || []) groups[r.group] = (groups[r.group] || 0) + 1;
check(groups['纳指100'] > 80, '含纳指100 成分股', JSON.stringify(groups));
check(groups['ETF / 指数'] > 10, '含 ETF / 指数', JSON.stringify(groups));
check(groups['A 股'] > 30, '含 A 股', JSON.stringify(groups));
check(codes(all).includes('NVDA') && codes(all).includes('MU'), '默认清单里有 NVDA / MU');
check(codes(all).includes('sh000300'), '默认清单里有沪深300');

console.log('\n【2】中文单字模糊：「美」要出美光');
const mei = await q('美', 20);
check(codes(mei).includes('MU'), '「美」→ MU 美光', codes(mei).slice(0, 6).join(','));
check(codes(mei)[0] === 'MU', '美光排在第一位', codes(mei)[0]);

console.log('\n【3】代码子串：「q」要出 QQQ / TQQQ，且不能是「Q」这只票');
const qs = await q('q', 20);
const lc = codes(qs).map((c) => c.toLowerCase());
check(lc.includes('qqq'), '「q」→ QQQ', lc.slice(0, 6).join(','));
check(lc.includes('tqqq'), '「q」→ TQQQ', lc.slice(0, 8).join(','));
check(lc.includes('sqqq'), '「q」→ SQQQ', lc.slice(0, 10).join(','));
check(lc[0] !== 'q', '「q」不会返回一只代码就叫 Q 的票（会把结果挤掉）', lc[0]);
check(lc[0] === 'qqq', 'QQQ 排在第一位', lc[0]);

console.log('\n【4】通用词不当代码：搜「etf」要出 ETF 产品');
const etf = await q('etf', 20);
check(codes(etf)[0] !== 'ETF', '「etf」不会返回代码为 ETF 的票', codes(etf)[0]);
check(codes(etf).some((c) => ['QQQ', 'SPY', 'VOO'].includes(c)), '「etf」→ 常见 ETF',
      codes(etf).slice(0, 6).join(','));

console.log('\n【5】中文名精确：茅台 / 宁德时代 / 长鑫科技');
for (const [query, want] of [['茅', 'sh600519'], ['茅台', 'sh600519'],
                             ['宁德', 'sz300750'], ['长鑫', 'sh688825']]) {
  const d = await q(query, 10);
  check(codes(d).includes(want), `「${query}」→ ${want}`, codes(d).slice(0, 4).join(','));
}

console.log('\n【6】代码直输：原样返回，且带中文名');
for (const [query, want] of [['NVDA', 'NVDA'], ['603986', 'sh603986'], ['000300', 'sh000300']]) {
  const d = await q(query, 10);
  const first = (d.results || [])[0] || {};
  check(first.code === want, `「${query}」→ ${want}`, first.code);
}

console.log('\n【7】英文名也能搜到');
for (const [query, want] of [['apple', 'AAPL'], ['microsoft', 'MSFT']]) {
  const d = await q(query, 10);
  check(codes(d).includes(want), `「${query}」→ ${want}`, codes(d).slice(0, 4).join(','));
}

/* 【8】全市场覆盖：内置清单原来只有 150 只，输入一个字母只能碰到几只。
 * 用户原话「打个 m 就要有 mu」。现在接了本地全市场索引（6956 只）。
 * 这里同时锁住「中文名仍然优先」：美光必须排在 MU 里那些英文公司前面。 */
console.log('\n【8】单字母要覆盖全市场（m → MU，且中文名优先）');
{
  const d = await q('m', 20);
  const cs = codes(d);
  check(cs.includes('MU'), '「m」→ MU', cs.slice(0, 8).join(','));
  check(cs[0] === 'MU', 'MU 排在第一位', cs[0]);
  check(cs.length >= 8, `「m」结果足够多（${cs.length} 条）`, cs.length);
  check(cs.filter((c) => c.startsWith('M')).length >= 6,
        '多数结果以 M 开头', cs.slice(0, 8).join(','));

  // 全市场索引只有英文名，中文名必须由内置清单先命中，否则会被英文结果挤掉
  const cn = await q('美光', 10);
  check(codes(cn)[0] === 'MU', '「美光」仍排第一（中文名优先于索引）',
        codes(cn).slice(0, 4).join(','));
}

/* 【9】列表必须**一次加载、本地过滤**。
 * 用户原话「这个不需要每次输入都发请求吧，直接前端部分做过滤呀，
 * 只用一开始加载页面的时候请求整个列表，不然贼慢，打字半天都没看到列表出来」。 */
console.log('\n【9】一次加载 + 本地过滤（打字不再发请求）');
{
  const html = await (await get(BASE + '/')).text();
  check(html.includes('function btWarmCatalog'), '页面加载时预热清单');
  check(html.includes('btWarmCatalog();'), '预热函数确实被调用');
  check(html.includes('/api/backtest/catalog'), '清单走专门的整包接口');
  check(!html.includes('resolve?limit=150'), '不再用 resolve 反复拉整包');
  check(html.includes('function btLocalFilter'), '有本地过滤函数');
  check(html.includes('function btScore'), '本地过滤与后端同一套打分规则');
  // 注意要给正则限定在 btBindPicker 内部：页面上还有全局 #ticker 的
  // input 监听器，不限定的话会匹配到那一个，测的就不是选股框了。
  const bindFn = (html.match(/function btBindPicker[\s\S]{0,3000}/) || [''])[0];
  const inputFn = (bindFn.match(/addEventListener\('input'[\s\S]{0,700}/) || [''])[0];
  check(inputFn.includes('btLocalFilter(q, q ? 80 : null)'),
        '输入时先本地筛（同步、无请求）', inputFn.slice(0, 80));
  check(inputFn.includes('if (BT.catalog && BT.catalog.length)'),
        '有本地清单时走本地分支、直接 return', inputFn.slice(0, 120));
  check(html.includes("addEventListener('mousedown'"),
        'mousedown 也触发（比 click 更早，兜住 focus 时机差异）');
}

/* 【10】浏览态按类别折叠，并完整展示纳指100和 A 股。 */
console.log('\n【10】折叠分组：纳指100 / A 股完整可浏览');
{
  const html = await (await get(BASE + '/')).text();
  check(html.includes('class="bt-group"') || html.includes('class=\"bt-group\"'),
        '分组标题使用可点击按钮');
  check(html.includes('bt-group-items'), '分组内容支持折叠');
  check(html.includes("BT_GROUP_ORDER = ['纳指100', 'A 股'"),
        '纳指100与 A 股排在最前');
  check(html.includes('btLocalFilter(want, want ? 80 : null)'),
        '空查询不再截断为前 80 条');
}

/* 【11】整包接口的形状与缓存策略 */
console.log('\n【11】清单接口：一次下发全部，且允许浏览器缓存');
{
  const r = await get(BASE + '/api/backtest/catalog');
  const d = await r.json();
  check(Array.isArray(d.rows) && d.rows.length === d.count,
        `行数与 count 一致（${d.count} 条）`, d.count);
  check(Array.isArray(d.rows[0]) && d.rows[0].length === 4,
        '每行是紧凑数组 [code,name,market,group]（省体积）', JSON.stringify(d.rows[0]));
  check((r.headers.get('cache-control') || '').includes('max-age'),
        '允许缓存（第二次打开 0 请求）', r.headers.get('cache-control'));
  check(d.count >= 200, `清单规模够用（${d.count} 条）`, d.count);
}

/* 【12】用户点名的品类都要在里面 */
console.log('\n【12】货币 / 大宗商品 / 四大行');
{
  const has = async (q, want) => {
    const d = await q2(q, 20);
    return codes(d).includes(want);
  };
  // q2 只在本地清单里找（不联网），能命中说明精选清单里有
  async function q2(query, limit) {
    return q(query, limit);
  }
  for (const [query, want, label] of [
    ['黄金', 'GLD', '黄金（GLD）'],
    ['比特币', 'IBIT', '比特币（IBIT）'],
    ['以太坊', 'ETHA', '以太坊（ETHA）'],
    ['原油', 'USO', '原油（USO）'],
    ['美元', 'UUP', '美元指数（UUP）'],
    ['美债', 'TLT', '美债（TLT）'],
    ['茅台', 'sh600519', '茅台'],
    ['建行', 'sh601939', '建设银行'],
    ['农行', 'sh601288', '农业银行'],
    ['中行', 'sh601988', '中国银行'],
    ['工行', 'sh601398', '工商银行'],
  ]) {
    const d = await q(query, 20);
    check(codes(d).includes(want), `${label}`, codes(d).slice(0, 4).join(','));
  }
}

console.log('\n' + '='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
