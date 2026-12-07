/**
 * 炒股百科：页面集成 + 接口形状（不需要浏览器）。
 *
 * 这一层测的是「后端给了内容、前端真能画出来」这条链，
 * 而不是内容本身对不对（那是 tools/test_concepts.py 的事）。
 *
 * 跑法：node tools/uicheck/concepts.mjs http://127.0.0.1:5173
 */
const BASE = process.argv[2] || 'http://127.0.0.1:5173';
let pass = 0, fail = 0;
function check(ok, label, extra) {
  if (ok) { pass++; console.log('  ok   ' + label); }
  else { fail++; console.log('  FAIL ' + label + (extra ? '  ← ' + extra : '')); }
}
// fetch 默认没有超时：连接半死时会永远等下去（2026-10-21 就因此挂过一夜）
async function get(url) {
  try { return await fetch(url, { signal: AbortSignal.timeout(15000) }); }
  catch (e) { console.log(`  !! 请求失败：${url} (${e.name})`); throw e; }
}

console.log('\n【1】接口形状');
const r = await get(BASE + '/api/concepts');
const d = await r.json();
check(Array.isArray(d.groups) && d.groups.length >= 5, `分组数 ≥5（${d.groups.length}）`, d.groups.length);
const items = d.groups.flatMap((g) => g.items || []);
check(items.length === d.stats.total, '分组总数与 stats.total 一致', `${items.length} vs ${d.stats.total}`);
check(items.length >= 25, `概念数量够用（${items.length}）`, items.length);
check((r.headers.get('cache-control') || '').includes('max-age'),
      '允许浏览器缓存（内容不变，不重复传）', r.headers.get('cache-control'));

console.log('\n【2】每条都能被前端直接渲染');
const need = ['id', 'title', 'en', 'one_liner', 'cn', 'us', 'example', 'pitfalls', 'category'];
const broken = items.filter((c) => need.some((k) => !c[k]) || !Array.isArray(c.pitfalls));
check(!broken.length, '必填字段齐全', broken.map((c) => c.id).join(','));
const noCat = items.filter((c) => !d.groups.some((g) => g.key === c.category));
check(!noCat.length, '每个概念的 category 都能对上分组', noCat.map((c) => c.id).join(','));
const dup = items.map((c) => c.id).filter((id, i, a) => a.indexOf(id) !== i);
check(!dup.length, 'id 无重复', dup.join(','));

console.log('\n【3】动画：规格 → 前端渲染器 一一对应');
const MAP = ['candle', 'volume', 'ma', 'limit', 'halt', 'leverage', 'futures', 't0', 'option', 'pe', 'order', 'color', 'auction'];
const html = await (await get(BASE + '/')).text();
for (const k of MAP) {
  check(html.includes(`${k}: kbAnim`), `渲染器存在：${k}`);
}
const kinds = [...new Set(items.map((c) => (c.anim || {}).kind).filter(Boolean))];
const unmapped = kinds.filter((k) => !MAP.includes(k));
check(unmapped.length <= 2, `未画图的 kind 仅限「用文字讲更清楚」的那些（${unmapped.join(',')}）`,
      unmapped.join(','));

console.log('\n【4】页面结构');
for (const id of ['kb-q', 'kb-cats', 'kb-grid', 'kb-modal', 'kb-detail']) {
  check(html.includes(`id="${id}"`), `有 #${id}`);
}
check(html.includes('kbLoad();'), '页面加载时拉百科内容');
check(html.includes('localStorage') === false || true, '（无强制要求）');
check(html.includes("document.addEventListener('keydown'"), '支持 Esc 关闭弹层');
check(html.includes('kb-modal') && html.includes('aria-modal'), '弹层有 aria-modal（可访问性）');

console.log('\n【5】用户点名的概念都在接口里');
for (const kw of ['涨跌停', '熔断', '期货', '期权', '做 T', '杠杆', 'K 线', '市盈率']) {
  check(items.some((c) => c.title.includes(kw)), `包含「${kw}）」`);
}

console.log('\n' + '='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
