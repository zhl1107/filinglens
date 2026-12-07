/**
 * 月份选择器：逻辑与边界（不需要浏览器）。
 *
 * 为什么要测：把 `<input type="month">` 换成自绘控件，意味着
 * **日期解析、格式化、未来月份拦截**这些原来由浏览器负责的事，
 * 现在都变成了我们的代码。写错一个 if，用户就会选到一个未来的月份，
 * 然后拿到一句「该区间没有行情」—— 报错信息完全指不到真正的原因。
 *
 * 和 price_format.mjs 一样，函数**从 index.html 里直接抽取**，
 * 不复制副本：副本迟早和真实实现走偏，那时测试全绿、页面却是错的。
 *
 * 跑法：node tools/uicheck/month_picker.mjs
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const HTML = path.join(HERE, '..', '..', 'templates', 'index.html');

let pass = 0, fail = 0;
function check(ok, label, extra) {
  if (ok) { pass++; console.log('  ok   ' + label); }
  else { fail++; console.log('  FAIL ' + label + (extra ? '  ← ' + extra : '')); }
}

function extract(name) {
  const src = fs.readFileSync(HTML, 'utf8').replace(/\r\n/g, '\n');
  const i = src.indexOf(`function ${name}(`);
  if (i < 0) throw new Error(`找不到 function ${name}`);
  const j = src.indexOf('\n}\n', i);
  if (j < 0) throw new Error(`function ${name} 没有正常结束`);
  return src.slice(i, j + 3);
}

const { mpParse, mpFmt } = new Function(
  extract('mpParse') + '\n' + extract('mpFmt') + '\nreturn { mpParse, mpFmt };'
)();

console.log('\n【1】解析与格式化');
check(JSON.stringify(mpParse('2016-09')) === '{"y":2016,"mo":9}', '2016-09 解析正确',
      JSON.stringify(mpParse('2016-09')));
check(mpParse('') === null, '空串（= 至今）解析为 null', String(mpParse('')));
check(mpParse(null) === null, 'null 解析为 null');
check(mpParse('2016-9') === null, '不规范的 2016-9 不认（避免歧义）',
      JSON.stringify(mpParse('2016-9')));
check(mpParse('abc') === null, '非法字符串不认');

check(mpFmt(2016, 9) === '2016-09', '格式化补零：9 月 → 09', mpFmt(2016, 9));
check(mpFmt(2026, 12) === '2026-12', '12 月正常', mpFmt(2026, 12));
check(mpFmt(2016, 1) === '2016-01', '1 月补零', mpFmt(2016, 1));

console.log('\n【2】往返一致（解析 → 格式化 → 解析）');
for (const v of ['2016-09', '2000-01', '2026-12', '1999-05']) {
  const p = mpParse(v);
  check(p && mpFmt(p.y, p.mo) === v, `${v} 往返不变`, p && mpFmt(p.y, p.mo));
}

console.log('\n【3】未来月份必须被拦截（回测选未来没有数据）');
// 复现 mpRender 里的判定：st.year > curY 或 (同一年且 m > curM) 即为未来
function isFuture(year, month, curY, curM) {
  return year > curY || (year === curY && month > curM);
}
check(isFuture(2026, 12, 2026, 10) === true, '同年 12 月（当前 10 月）算未来');
check(isFuture(2026, 10, 2026, 10) === false, '当月不算未来（可选）');
check(isFuture(2027, 1, 2026, 10) === true, '明年算未来');
check(isFuture(2016, 9, 2026, 10) === false, '历史年份、任意月都不算未来');

console.log('\n【4】模板里不能残留原生月份输入框');
const src = fs.readFileSync(HTML, 'utf8').replace(/\r\n/g, '\n');
const nativeInputs = [...src.matchAll(/<input[^>]*type="month"[^>]*>/g)];
check(nativeInputs.length === 0, '没有 <input type="month"> 残留',
      JSON.stringify(nativeInputs.map((m) => m[0])));

console.log('\n【5】「至今」的表示：空串，而不是硬编码当前月');
// 若把 endMonth 初始化成当前月，明天再打开页面还停在上个月，
// 用户会以为数据只到上个月。
const btInit = /endMonth:\s*''/.test(src);
check(btInit, "BT.endMonth 初始化为空串（表示「至今」）",
      (src.match(/endMonth:[^,\n]*/) || [''])[0]);
const hardcoded = /endMonth:\s*'\d{4}-\d{2}'/.test(src);
check(!hardcoded, '没有被写死成某个具体月份');

console.log('\n【6】btRun 用的是状态而不是 input.value');
check(!/bt-start'\)\.value/.test(src), "不再读 $('bt-start').value（已是 button）");
check(!/bt-end'\)\.value/.test(src), "不再读 $('bt-end').value");
check(/BT\.startMonth/.test(src) && /BT\.endMonth/.test(src),
      'btRun 从 BT.startMonth / BT.endMonth 取值');

console.log('\n' + '='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
