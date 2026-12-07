/** 选股下拉框的折叠分组与完整清单 DOM 验证。 */
import { Browser } from './cdp.mjs';

const BASE = process.argv[2] || 'http://127.0.0.1:5173';
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let pass = 0;
let fail = 0;

function check(ok, label, extra = '') {
  if (ok) {
    pass += 1;
    console.log(`  ok   ${label}`);
  } else {
    fail += 1;
    console.log(`  FAIL ${label}${extra ? `  <- ${extra}` : ''}`);
  }
}

const browser = await Browser.launch({ width: 1400, height: 900 });
try {
  await browser.goto(BASE);
  await browser.waitFor(`typeof BT !== 'undefined' && Array.isArray(BT.catalog) && BT.catalog.length > 200`, {
    label: '选股清单预热',
    timeoutMs: 20000,
  });

  const initial = await browser.evaluate(`(() => {
    btOpenList('a');
    const box = document.getElementById('bt-list-a');
    return {
      groups: [...box.querySelectorAll('.bt-group')].map((x) => x.textContent.trim()),
      expanded: [...box.querySelectorAll('.bt-group[aria-expanded="true"]')].length,
      rows: box.querySelectorAll('.bt-opt').length,
    };
  })()`);
  check(initial.rows === 277, '浏览态完整渲染 277 条，不再截断 80 条', JSON.stringify(initial));
  check(initial.groups[0].startsWith('纳指100') && initial.groups[1].startsWith('A 股'),
        '纳指100与 A 股排在前两个折叠项', initial.groups.slice(0, 3).join(' / '));
  check(initial.expanded === 0, '初始状态全部折叠');

  const ndx = await browser.evaluate(`(() => {
    const box = document.getElementById('bt-list-a');
    const btn = [...box.querySelectorAll('.bt-group')].find((x) => x.dataset.group === '纳指100');
    btn.click();
    const body = btn.nextElementSibling;
    return { open: btn.getAttribute('aria-expanded'), hidden: body.hidden,
             count: body.querySelectorAll('.bt-opt').length,
             first: body.querySelector('.bt-opt')?.dataset.code || '' };
  })()`);
  check(ndx.open === 'true' && !ndx.hidden, '纳指100可展开', JSON.stringify(ndx));
  check(ndx.count > 80 && ndx.first === 'NVDA', `纳指100完整列出 ${ndx.count} 只`, JSON.stringify(ndx));

  const cn = await browser.evaluate(`(() => {
    const box = document.getElementById('bt-list-a');
    const ndxBtn = [...box.querySelectorAll('.bt-group')].find((x) => x.dataset.group === '纳指100');
    const cnBtn = [...box.querySelectorAll('.bt-group')].find((x) => x.dataset.group === 'A 股');
    cnBtn.click();
    const body = cnBtn.nextElementSibling;
    const codes = [...body.querySelectorAll('.bt-opt')].map((x) => x.dataset.code);
    return { cnOpen: cnBtn.getAttribute('aria-expanded'), ndxOpen: ndxBtn.getAttribute('aria-expanded'),
             count: codes.length, hasIndex: codes.includes('sh000300'),
             hasMoutai: codes.includes('sh600519') };
  })()`);
  check(cn.cnOpen === 'true' && cn.ndxOpen === 'false', '展开 A 股时自动折叠纳指100', JSON.stringify(cn));
  check(cn.count > 80 && cn.hasIndex && cn.hasMoutai, `A 股完整列出 ${cn.count} 只且可选`, JSON.stringify(cn));

  const report = browser.report();
  check(report.clean, '页面无 JavaScript 异常', JSON.stringify(report));
} finally {
  await browser.close();
}

console.log(`\n结论：${pass} 通过 / ${fail} 失败`);
process.exit(fail ? 1 : 0);
