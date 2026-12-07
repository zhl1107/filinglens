/**
 * 价格显示精度：不能一律 toFixed(2)。
 *
 * 用户反馈（2026-10-20 截图）：盘前价 886.86 只显示两位，而源站给的是
 * 887.81 / -17.09 —— 高价股的数据常带三位小数（同日 MU：
 * 今开 913.545、52 周低 191.985），固定两位会把真实价格改掉。
 *
 * 这个脚本从 templates/index.html 里**直接抽取** fmtPrice / fmtChg 的源码来跑，
 * 而不是复制一份 —— 复制的那份迟早和真实实现走偏，那时测试全绿、
 * 页面却是错的，比没有测试更危险。
 *
 * 跑法：node tools/uicheck/price_format.mjs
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

/** 从 HTML 里抠出一个顶层 function 的源码（到第一个行首 `}` 为止） */
function extract(name) {
  // 统一换行：仓库里的 index.html 是 CRLF，直接按 '\n}\n' 找永远找不到
  const src = fs.readFileSync(HTML, 'utf8').replace(/\r\n/g, '\n');
  const i = src.indexOf(`function ${name}(`);
  if (i < 0) throw new Error(`找不到 function ${name}`);
  const j = src.indexOf('\n}\n', i);
  if (j < 0) throw new Error(`function ${name} 没有正常结束`);
  return src.slice(i, j + 3);
}

// fmtChg 内部会调用 fmtPrice，所以必须放进**同一个作用域**构造，
// 分开 eval 会得到「fmtPrice is not defined」（踩过一次）
const [fmtPrice, fmtChg] = new Function(
  extract('fmtPrice') + '\n' + extract('fmtChg') + '\nreturn [fmtPrice, fmtChg];'
)();

console.log('\n【1】源站真实数据必须原样显示，不能被四舍五入改掉');
// 这些值来自 2026-10-20 实际抓取（MU）
const cases = [
  [913.545, '913.545'], [191.985, '191.985'], [926.81, '926.810'],
  [900.57, '900.570'], [1254.85, '1254.850'],
];
for (const [v, want] of cases) {
  check(fmtPrice(v) === want, `${v} → ${want}`, fmtPrice(v));
}

console.log('\n【2】固定三位小数，末尾补零（用户明确要求）');
// 原话：「为什么还是两位数，补零也补到三位啊」。
// 215.13 必须显示成 215.130 —— 一列数字竖排时，小数点要对齐才好扫读。
// （早先的实现在这里做的是「去末尾 0」，正好和这个要求相反。）
check(fmtPrice(215.13) === '215.130', '215.13 → 215.130（补零到三位）', fmtPrice(215.13));
check(fmtPrice(904.9) === '904.900', '904.9 → 904.900', fmtPrice(904.9));
check(fmtPrice(887.81) === '887.810', '887.81 → 887.810', fmtPrice(887.81));
check(fmtPrice(100) === '100.000', '100 → 100.000（整数也补三位）', fmtPrice(100));
check(fmtPrice(1000.5) === '1000.500', '1000.5 → 1000.500', fmtPrice(1000.5));
// 关键：补零不能把**整数位**的 0 弄丢（曾经踩过 904.9 → 904）
check(fmtPrice(904.9).startsWith('904.'), '整数位 904 没有被削成 90', fmtPrice(904.9));

console.log('\n【3】仙股价位要有更多小数位');
check(fmtPrice(0.1234) === '0.12340', '0.1234 → 0.12340', fmtPrice(0.1234));
check(fmtPrice(0.05) === '0.05000', '0.05 → 0.05000', fmtPrice(0.05));
// 一位数价位如果只给三位小数，会把「几分钱」级别的变化抹平
check(fmtPrice(0.01234).split('.')[1].length >= 4, '低于 1 元时至少保留 4 位小数',
      fmtPrice(0.01234));

console.log('\n【4】空值与非数字');
check(fmtPrice(null) === '—', 'null → —');
check(fmtPrice(undefined) === '—', 'undefined → —');
check(fmtPrice(NaN) === '—', 'NaN → —');

console.log('\n【5】涨跌额跟价格同精度（也是三位）');
// 截图里显示的是「-0.90% (-1.96)」，涨跌额其实是价格差，应与价格同精度
check(fmtChg(-0.9, -1.96) === '-0.90%（-1.960）', '涨跌额补零到三位',
      fmtChg(-0.9, -1.96));
check(fmtChg(-1.99, -17.09) === '-1.99%（-17.090）', '涨跌额 -17.09 → -17.090',
      fmtChg(-1.99, -17.09));
check(fmtChg(2.97, 26.06) === '+2.97%（+26.060）', '正号正确', fmtChg(2.97, 26.06));
check(fmtChg(2.97, null) === '+2.97%', '没有涨跌额时只给百分比', fmtChg(2.97, null));
// 百分比永远是 2 位，不跟着价格补到 3 —— 百分比没有「分」这个概念
check(/^[+-]\d+\.\d{2}%/.test(fmtChg(-0.9, null)), '百分比仍是 2 位',
      fmtChg(-0.9, null));

console.log('\n【6】页面里不能再有「价格固定两位」的残留');
const src = fs.readFileSync(HTML, 'utf8').replace(/\r\n/g, '\n');
// 只看代码行，注释里提到旧写法是有意的（记录踩过的坑）
const codeLines = src.split('\n').filter((l) => !l.trim().startsWith('//'));
const priceToFixed2 = codeLines.filter((l) =>
  /\.price\)\.toFixed\(2\)|regular_close\)\.toFixed\(2\)|Number\(regClose\)\.toFixed\(2\)/.test(l));
check(priceToFixed2.length === 0, '没有价格被硬编码成 toFixed(2)',
      JSON.stringify(priceToFixed2.slice(0, 2)));

console.log('\n' + '='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
