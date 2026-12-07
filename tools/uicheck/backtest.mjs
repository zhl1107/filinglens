/**
 * 历史回报回测面板的页面验证。
 *
 * 为什么单独一个文件：这块是**新加在最上方**的入口，它出错的方式很特别 ——
 * 算错了不会报错，只会给出一个很好看的数字。所以这里既验证「渲染出来了」，
 * 也验证「口径那句话确实写着」—— 少了那句「未计分红」，结果就会被误读。
 *
 * 跑法：先起服务，然后
 *   FL_BASE=http://127.0.0.1:5180 node tools/uicheck/backtest.mjs
 */
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Browser } from './cdp.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BASE = process.env.FL_BASE || 'http://127.0.0.1:5173';
const SHOTS = path.join(HERE, 'shots');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let pass = 0, fail = 0;
function check(ok, label, extra) {
  if (ok) { pass++; console.log('  ok   ' + label); }
  else { fail++; console.log('  FAIL ' + label + (extra ? '  ← ' + extra : '')); }
}

const b = await Browser.launch({ width: 1400, height: 1000 });
try {
  await b.goto(BASE);
  await sleep(1500);

  // 1. 面板在页面**最上方**（用户明确要求的位置），且在第一名卡片之前
  const order = await b.evaluate(`(() => {
    const bt = document.getElementById('bt-card');
    if (!bt) return null;
    const cards = [...document.querySelectorAll('.wrap > .card')];
    return { index: cards.indexOf(bt), count: cards.length,
             top: bt.getBoundingClientRect().top + window.scrollY };
  })()`);
  check(order && order.index === 0, '回测面板是页面第一张卡片', order && JSON.stringify(order));

  // 2. 默认是「两只对比」，两个输入框可见
  const vis = await b.evaluate(`(() => ({
    cmp: getComputedStyle(document.getElementById('bt-form-compare')).display !== 'none',
    one: getComputedStyle(document.getElementById('bt-form-single')).display !== 'none',
  }))()`);
  check(vis.cmp && !vis.one, '默认进入对比模式（另一组输入隐藏）', JSON.stringify(vis));

  // 3. 跑一次对比：NVDA vs MU，2026-01 至今
  await b.evaluate(`(() => {
    document.getElementById('bt-a').value = 'AAPL';
    document.getElementById('bt-b').value = 'MU';
    document.getElementById('bt-amt-cmp').value = '200000';
    document.getElementById('bt-start').value = '2026-01';
    document.getElementById('bt-end').value = '';
    document.getElementById('bt-go').click();
  })()`);
  await b.waitFor(`document.getElementById('bt-out') && document.getElementById('bt-out').style.display !== 'none'`,
                  { label: '对比结果渲染', timeoutMs: 120000 });
  await sleep(800);

  const hero = await b.evaluate(`document.getElementById('bt-hero').textContent`);
  check(/多赚/.test(hero), '对比结果有「多赚 N 个百分点」的结论行', hero.slice(0, 80));
  const chip = await b.evaluate(`document.querySelector('#bt-hero .bt-chip')?.textContent || ''`);
  check(/未计分红/.test(chip), '口径徽章明确写「未计分红」', chip);

  const rowsN = await b.evaluate(`document.querySelectorAll('#bt-table tr').length`);
  check(rowsN >= 3, '对比表格有表头 + 两行标的', 'rows=' + rowsN);

  const canvas = await b.evaluate(`(() => {
    const c = document.querySelector('#bt-chart canvas');
    return c ? { w: c.width, h: c.height } : null;
  })()`);
  check(canvas && canvas.w > 300, '对比曲线画出来了', JSON.stringify(canvas));

  const dis = await b.evaluate(`document.getElementById('bt-disclaimer').textContent`);
  check(/不构成投资建议/.test(dis), '底部有免责声明', dis.slice(0, 60));

  await b.evaluate(`document.getElementById('bt-card').scrollIntoView({block:'start'})`);
  await sleep(400);
  await b.screenshot(path.join(SHOTS, 'bt-compare.png'));

  // 4. 切到单只 + 定投
  await b.evaluate(`document.querySelector('[data-bt-mode="single"]').click()`);
  await sleep(200);
  const single = await b.evaluate(`(() => ({
    cmp: getComputedStyle(document.getElementById('bt-form-compare')).display !== 'none',
    one: getComputedStyle(document.getElementById('bt-form-single')).display !== 'none',
  }))()`);
  check(!single.cmp && single.one, '切到单只模式后输入组正确切换', JSON.stringify(single));

  await b.evaluate(`document.querySelector('[data-bt-way="dca"]').click()`);
  await sleep(200);
  const label = await b.evaluate(`document.getElementById('bt-amt-one').closest('.bt-field').textContent.trim()`);
  check(/每月/.test(label), '切到定投后金额标签改成「每月」', label);
  check(await b.evaluate(`document.getElementById('bt-amt-cmp').value === '2000'`),
        '对比组金额自动从 200000 改成 2000（避免把总额当每月）');

  await b.evaluate(`(() => {
    document.getElementById('bt-one').value = '000300';
    document.getElementById('bt-amt-one').value = '2000';
    document.getElementById('bt-start').value = '2005-01';
    document.getElementById('bt-go').click();
  })()`);
  await b.waitFor(`/定投|市值/.test(document.getElementById('bt-hero').textContent || '')`,
                  { label: '定投结果渲染', timeoutMs: 120000 });
  await sleep(800);

  const hero2 = await b.evaluate(`document.getElementById('bt-hero').textContent`);
  check(/累计投入/.test(hero2), '定投结果显示累计投入', hero2.slice(0, 90));
  const notes2 = await b.evaluate(`document.getElementById('bt-notes').textContent`);
  check(/最差时点/.test(notes2), '定投显示「中途最差时点」', notes2.slice(0, 90));
  await b.evaluate(`document.getElementById('bt-card').scrollIntoView({block:'start'})`);
  await sleep(400);
  await b.screenshot(path.join(SHOTS, 'bt-dca.png'));

  // 5. 数据空洞必须报错而不是静默给出短区间
  await b.evaluate(`(() => {
    document.getElementById('bt-one').value = 'QQQ';
    document.getElementById('bt-start').value = '2005-01';
    document.getElementById('bt-go').click();
  })()`);
  await b.waitFor(`/没有行情|无法从/.test(document.getElementById('bt-status').textContent || '')`,
                  { label: 'QQQ 空洞报错', timeoutMs: 120000 });
  const st = await b.evaluate(`document.getElementById('bt-status').textContent`);
  check(/没有行情|无法从/.test(st), '起点落在数据空洞里时明确报错，不静默截短', st.slice(0, 90));

  // 6. 没有未捕获异常
  const rep = b.report();
  check((rep.exceptions || []).length === 0, '页面无未捕获异常',
        JSON.stringify((rep.exceptions || []).slice(0, 2)));
} finally {
  await b.close();
}

console.log('='.repeat(60));
console.log(` 结论：${pass} 通过 / ${fail} 失败`);
console.log('='.repeat(60));
process.exit(fail ? 1 : 0);
