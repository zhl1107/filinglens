/**
 * 验证「客服问答面板」在真实浏览器里能用：问得出去、答得回来、能核对来源。
 *
 * 为什么问答面板必须做 UI 验证（而不是只测接口）：
 *   1. 回答是多行纯文本，靠 CSS `white-space: pre-wrap` 才不会被压成一坨 ——
 *      接口测试完全看不出这一点
 *   2. 「查了哪些数据」是靠点击展开的，展开后有没有内容只有浏览器知道
 *   3. 前端最容易犯的错是**把上一个问题的答案留在屏幕上**，让人以为那是新答案
 *   4. 买卖类问题的边界是在接口层保证的（只给材料、不给结论），但用户看到的是
 *      页面上那段话 + 那枚徽章，得确认它们真的渲染出来了
 *   5. 【4】【5】两组的断言跟着口径改过一轮：以前是「断言它明确拒答」，
 *      现在是「断言它把四个维度给全了、且一句买卖指令都没有」——
 *      拒答文案一变，旧断言就会红，而红的是断言不是功能，最容易误判
 *
 *   node ask.mjs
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

/** 发一个问题并等回答落地 */
async function ask(b, question, timeoutMs = 120000) {
  await b.setInput('#ask-input', question);
  await b.evaluate(`(() => { document.getElementById('ask-go').click(); return true; })()`);
  await b.waitFor(
    `(() => {
      const a = document.getElementById('ask-answer');
      const btn = document.getElementById('ask-go');
      const t = a.textContent.trim();
      return !btn.disabled && t && t !== '正在取数…' && !t.startsWith('正在取数');
    })()`,
    { timeoutMs, label: `回答就绪：${question}` },
  );
  return b.evaluate(`({
    answer: document.getElementById('ask-answer').textContent.trim(),
    badges: [...document.querySelectorAll('#ask-badges .ask-badge')].map(e => e.textContent.trim()),
    srcSum: document.getElementById('ask-src-sum').textContent.trim(),
    srcCount: document.querySelectorAll('#ask-src-body .src-item').length,
    srcText: document.getElementById('ask-src-body').textContent.trim(),
    foot: document.getElementById('ask-foot').textContent.trim(),
    scope: document.getElementById('ask-scope').textContent.trim(),
    answerBox: (() => {
      const el = document.getElementById('ask-answer');
      const cs = getComputedStyle(el);
      return { whiteSpace: cs.whiteSpace, height: el.getBoundingClientRect().height };
    })(),
  })`);
}

const b = await Browser.launch({ width: 1400, height: 1000 });

try {
  await b.goto('http://127.0.0.1:5173/');

  const here = await b.evaluate(`location.href`);
  check(here.includes('127.0.0.1:5173'), '驱动的是被测页面本身', here);

  /* ---------- 1. 面板存在且位置合理 ---------- */
  say('\n【1】面板本身');
  const panel = await b.evaluate(`({
    exists: !!document.getElementById('ask-card'),
    h2: (document.getElementById('ask-card') || {}).querySelector
        ? document.getElementById('ask-card').querySelector('h2').textContent.trim() : '',
    // 面板应该在排行榜之上 —— 它是入口，不该埋在页面底部
    aboveRank: (() => {
      const a = document.getElementById('ask-card');
      const r = [...document.querySelectorAll('.card')].find(c => c.querySelector('h2')
        && c.querySelector('h2').textContent.includes('美股排行'));
      return !!a && !!r && (a.compareDocumentPosition(r) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
    })(),
    chips: [...document.querySelectorAll('#ask-chips .mini')].map(e => e.textContent.trim()),
    hint: document.getElementById('ask-hint').textContent.trim(),
    sub: document.getElementById('ask-card').querySelector('.sub').textContent.replace(/\\s+/g, ' ').trim(),
  })`);
  check(panel.exists, '问答卡片已渲染');
  check(panel.aboveRank, '卡片在「美股排行」之上（作为入口）');
  check(panel.chips.length >= 5, '有快捷提问按钮', `${panel.chips.length} 个`);
  check(/买卖建议/.test(panel.sub) && /来源/.test(panel.sub),
        '卡片上先讲清「不给建议、只给事实+来源」', panel.sub.slice(0, 60));

  // 等首屏分析跑起来，页面标的有了值
  await b.waitFor(`document.getElementById('live-state').textContent.trim() !== '读取中…'`,
    { timeoutMs: 60000, label: '状态条就绪' });
  await b.waitFor(`document.getElementById('ask-scope').textContent.trim() !== '–'`,
    { timeoutMs: 60000, label: '问答面板的标的作用域' });
  const scope = await b.evaluate(`document.getElementById('ask-scope').textContent.trim()`);
  check(scope === '全市场问答', '问答面板独立于当前标的', scope);

  /* ---------- 2. 问一个数据类问题 ---------- */
  say('\n【2】数据类问题：现在多少钱');
  const a1 = await ask(b, 'NVDA 现在多少钱');
  say(`   答：${a1.answer.slice(0, 110).replace(/\n/g, ' | ')}`);
  say(`   徽章：${a1.badges.join(' / ')}`);
  check(/\$\d/.test(a1.answer), '回答里有价格数字', a1.answer.slice(0, 40));
  check(/[+\-]\d+\.\d+%/.test(a1.answer), '回答里有涨跌幅');
  check(/美东/.test(a1.answer), '回答里注明了时点');
  check(a1.answerBox.whiteSpace === 'pre-wrap',
        '回答区保留换行（否则多段会压成一坨）', a1.answerBox.whiteSpace);
  check(a1.answerBox.height > 30, '回答区确实占了高度', `${Math.round(a1.answerBox.height)}px`);
  check(a1.badges.some((x) => /规则引擎|大模型/.test(x)), '标注了用哪个引擎选工具',
        a1.badges.join('/'));
  check(a1.badges.some((x) => /ms$/.test(x)), '标注了耗时');
  check(/没有买卖建议|不构成投资建议/.test(a1.foot), '页脚有免责声明', a1.foot.slice(0, 50));

  /* ---------- 3. 「查了哪些数据」要真的能展开 ---------- */
  say('\n【3】查了哪些数据');
  check(a1.srcCount >= 1, '列出了工具调用', `${a1.srcCount} 条`);
  check(/报价/.test(a1.srcText), '标出了调用的工具名', a1.srcText.slice(0, 60));
  check(/来源\s*sina/.test(a1.srcText), '标出了数据来源', a1.srcText.slice(0, 90));
  check(/取数于\s*\d{4}-\d{2}-\d{2}/.test(a1.srcText), '标出了取数时点');
  const opened = await b.evaluate(`(() => {
    const d = document.getElementById('ask-src');
    d.open = true;
    const body = document.getElementById('ask-src-body');
    const vis = body.getBoundingClientRect().height > 0 && getComputedStyle(body).display !== 'none';
    return { open: d.open, visible: vis, h: Math.round(body.getBoundingClientRect().height) };
  })()`);
  check(opened.open && opened.visible && opened.h > 30,
        '展开后确实显示了取数明细', JSON.stringify(opened));
  await b.screenshot(shot('ask-01-quote.png'));

  /* ---------- 4. 合规：买卖类问题给材料、不给结论 ---------- */
  say('\n【4】合规：能不能买 → 给四个维度的材料');
  const a2 = await ask(b, 'NVDA 可以买吗');
  say(`   答：${a2.answer.slice(0, 90).replace(/\n/g, ' | ')}`);
  say(`   徽章：${a2.badges.join(' / ')}`);
  check(a2.badges.some((x) => /本次给的是判断材料/.test(x)),
        '界面上标出「给的是判断材料，不是结论」', a2.badges.join('/'));
  // 四个维度是这次改动的核心：答案的**结构**由代码保证，不靠模型自觉。
  for (const dim of ['一、现在什么价', '二、公司挣不挣钱',
                     '三、华尔街怎么看', '四、公司自己承认变了什么']) {
    check(a2.answer.includes(`【${dim}`), `维度齐全：${dim}`);
  }
  check(!/^不会、也不能回答/.test(a2.answer.trim()),
        '不再以「我不会回答」开头（改成直接给材料）', a2.answer.slice(0, 30));
  check(/第三方/.test(a2.answer), '第三方观点被明确标出（不能和事实混讲）');
  // 这是这次的底线：可以引用别人的评级/目标价，但**不能出现祈使式的买卖指令**。
  // 「买入 33 家」不算 —— 那是评级分布，不是让人去买。
  check(!/建议买入|建议卖出|建议加仓|建议减仓|可以抄底|该买入|应该买/.test(a2.answer),
        '一个买卖指令都没有（只陈述，不指使）');
  check(a2.srcCount >= 4, '四个维度各自调了工具', `${a2.srcCount} 条`);
  check(/财务基本面/.test(a2.srcText) && /第三方分析师看法/.test(a2.srcText),
        '明细里能看到财务与分析师两条', a2.srcText.slice(0, 80));
  await b.screenshot(shot('ask-02-materials.png'));

  /* ---------- 5. 买卖类问题里夹带的具体问题也要答 ---------- */
  // 这一组守的是一个真实踩出来的坑：改口径后只走四个维度，把后半句
  // 「最近的财报多久出」吞了 —— 用户明确问的东西装作没看见，和不给结论是两回事。
  say('\n【5】买卖类问题里夹带的具体数据问题（不能被吞掉）');
  const a3 = await ask(b, 'NVDA 可不可以买，最近的财报多久出');
  say(`   答（末段）：${a3.answer.slice(-160).replace(/\n/g, ' | ')}`);
  check(/另外，你这个问题里还夹带了具体问题/.test(a3.answer),
        '夹带的问题单独起一段，并说明它不属于四个维度');
  check(/财报预告在\s*\d{4}-\d{2}-\d{2}/.test(a3.answer), '给出了真实的财报预告日期');
  check(a3.srcCount >= 1 && /财报日期/.test(a3.srcText), '明细里列了财报日期工具');
  check(/一、现在什么价/.test(a3.answer) && /三、华尔街怎么看/.test(a3.answer),
        '四个维度没有被夹带问题挤掉');
  check(!/知识库/.test(a3.srcText), '买卖类问题一律不查知识库（不拿术语表答投资问题）');

  /* ---------- 6. 换问题不能残留旧答案 ---------- */
  say('\n【6】连续提问：旧答案不能冒充新答案');
  const a4 = await ask(b, '20-F 是什么');
  check(!/\$\d+\.\d+/.test(a4.answer), '术语问题的回答里没有残留上一问的价格数字',
        a4.answer.slice(0, 60));
  check(/20-F/.test(a4.answer), '答的是 20-F', a4.answer.slice(0, 50));
  check(/知识库/.test(a4.srcText) || a4.srcCount === 0, '明细指向知识库');

  /* ---------- 7. 快捷按钮 ---------- */
  say('\n【7】快捷提问按钮');
  await b.evaluate(`(() => {
    const el = [...document.querySelectorAll('#ask-chips .mini')]
      .find(e => e.textContent.includes('美股开盘'));
    el.click(); return true;
  })()`);
  await b.waitFor(`(() => {
    const t = document.getElementById('ask-answer').textContent;
    return t.includes('美股当前状态');
  })()`, { timeoutMs: 60000, label: '快捷提问回答就绪' });
  const a5 = await b.evaluate(`({
    q: document.getElementById('ask-input').value,
    a: document.getElementById('ask-answer').textContent.trim(),
  })`);
  check(a5.q.includes('美股开盘'), '点击快捷按钮会回填输入框', a5.q);
  check(/美股当前状态：(盘前|交易中|盘后|已收盘|周末休市)/.test(a5.a),
        '回答给出了真实的交易时段', a5.a.slice(0, 40));

  /* ---------- 8. 空输入不报错 ---------- */
  say('\n【8】边界：空输入');
  await b.setInput('#ask-input', '');
  await b.evaluate(`(() => { document.getElementById('ask-go').click(); return true; })()`);
  await sleep(400);
  const hint = await b.evaluate(`document.getElementById('ask-hint').textContent.trim()`);
  check(/先输入一个问题/.test(hint), '空输入给提示而不是发请求', hint);

  await b.screenshot(shot('ask-03-final.png'));

  say('\n' + '='.repeat(60));
  say(` 结论：${pass} 通过 / ${fail} 失败`);
  say('='.repeat(60));
  process.exitCode = fail ? 1 : 0;
} catch (err) {
  say(`\n💥 运行中断：${err.message}`);
  try { await b.screenshot(shot('ask-error.png')); } catch { /* 截图失败就算了 */ }
  process.exitCode = 1;
} finally {
  await b.close();
}
