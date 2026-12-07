/**
 * 生成 README / 简历用的界面截图到 docs/screenshots/。
 * 依赖 ./cdp.mjs（零依赖，用系统自带 Edge 无头模式跑）。
 *
 *   node shots.mjs
 */
import { Browser } from './cdp.mjs';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const OUT = path.resolve(HERE, '../../docs/screenshots');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const b = await Browser.launch({ width: 1400, height: 1000 });

/**
 * 按「页面坐标里的一个矩形」裁图。传一段返回 {left,top,right,bottom} 的 JS
 * （getBoundingClientRect 是视口坐标，表达式里自己加 scroll 偏移）。
 * 二倍图，放进文档里不糊。
 */
async function shootBox(expr, filename, { pad = 14, maxH = 0 } = {}) {
  const box = await b.evaluate(`(() => {
    const r = (${expr});
    if (!r) return null;
    const sx = window.scrollX, sy = window.scrollY;
    return { left: r.left + sx, top: r.top + sy, right: r.right + sx, bottom: r.bottom + sy };
  })()`);
  // maxH：答案类区域能有几千像素高，全拍下来放进文档里没法看。
  // 截前 N 像素，并在图注里说清「只截了开头」。
  if (box && maxH > 0) box.bottom = Math.min(box.bottom, box.top + maxH);
  const w = box ? box.right - box.left : 0;
  const h = box ? box.bottom - box.top : 0;
  if (!box || w <= 0 || h <= 0) throw new Error(`截图区域无效：${filename}`);

  const res = await b.send('Page.captureScreenshot', {
    format: 'png',
    captureBeyondViewport: true,
    clip: {
      x: Math.max(0, box.left - pad),
      y: Math.max(0, box.top - pad),
      width: w + pad * 2,
      height: h + pad * 2,
      scale: 2,
    },
  });
  fs.mkdirSync(OUT, { recursive: true });
  fs.writeFileSync(path.join(OUT, filename), Buffer.from(res.data, 'base64'));
  console.log(`✅ ${filename}  (${w.toFixed(0)}×${h.toFixed(0)} → 2x)`);
}

/** 单个元素的矩形表达式 */
const el = (sel) => `(() => { const e = document.querySelector(${JSON.stringify(sel)}); return e && e.getBoundingClientRect(); })()`;

try {
  await b.goto('http://127.0.0.1:5173/');
  await b.waitFor(`document.querySelectorAll('#rank .rk').length >= 10`, { timeoutMs: 90000 });
  await b.waitFor(`/分析完成|暂时无法对比/.test(document.getElementById('status').textContent)`,
    { timeoutMs: 300000 });
  await sleep(600);

  // 01 首页：页头 + 搜索 + 排行榜（整页会拖到几千像素，不适合放文档）
  await shootBox(
    `(() => {
      const top = document.querySelector('header').getBoundingClientRect();
      const rk = document.querySelector('#rank').closest('.card').getBoundingClientRect();
      return { left: top.left, top: top.top, right: top.right, bottom: rk.bottom };
    })()`,
    '01-首页-排行.png',
    { pad: 0 },
  );

  // 02 搜索下拉：中文名能带出交易所，这是双源合并的价值所在
  await b.setInput('#ticker', '英伟达');
  await b.waitFor(`document.querySelectorAll('#sugg .row').length > 0`, { timeoutMs: 20000 });
  await sleep(400);
  await shootBox(el('.search'), '02-搜索下拉.png', { pad: 18 });
  await b.pressKey('Escape');
  await sleep(200);

  // 03~05 用 EVO 出图 —— 20-F 外国私人发行人，
  // 正好体现"不只支持 10-K，BABA / TSM / NVO 这类也能比"
  await b.setInput('#ticker', 'EVO');
  await b.pressKey('Escape');
  await sleep(200);
  await b.evaluate(`document.getElementById('go').click()`);
  await b.waitFor(`/分析完成/.test(document.getElementById('status').textContent)`, {
    label: 'EVO 分析', timeoutMs: 300000,
  });
  await sleep(900);

  // 03 K 线（含盘前/盘后报价、数据时间戳、定期报告提交日标注）
  await shootBox(
    `(() => {
      const q = document.getElementById('quote-line');
      const m = document.getElementById('quote-meta').getBoundingClientRect();
      const c = document.getElementById('chart').getBoundingClientRect();
      // 报价行在时间戳上面；没有报价（比如校验没过）时就退回时间戳
      const top = (q && q.style.display !== 'none')
        ? Math.min(q.getBoundingClientRect().top, m.top) : m.top;
      return { left: c.left, top, right: c.right, bottom: c.bottom };
    })()`,
    '03-K线.png',
    { pad: 18 },
  );

  // 04 分析结果：差异统计 + 大模型总览
  await shootBox(
    `(() => {
      const a = document.getElementById('meta').closest('.card').getBoundingClientRect();
      const s = document.getElementById('summary-card');
      const c = (s && s.style.display !== 'none') ? s.getBoundingClientRect() : a;
      return { left: Math.min(a.left, c.left), top: a.top, right: Math.max(a.right, c.right), bottom: c.bottom };
    })()`,
    '04-分析结果.png',
  );

  // 05 差异对照清单：改用 NVDA 出图 —— 它的内置中文译文覆盖最全（EVO 只有主题提示，
  //    截出来满屏「暂未发现变动」，看不出这个模块到底做了什么）。
  //    同时这一版把「删了什么」默认摊开并加了删除线，图里必须能看见划线。
  await b.setInput('#ticker', 'NVDA');
  await b.pressKey('Escape');
  await sleep(200);
  await b.evaluate(`document.getElementById('go').click()`);
  await b.waitFor(`/分析完成/.test(document.getElementById('status').textContent)`, {
    label: 'NVDA 分析', timeoutMs: 300000,
  });
  await sleep(900);
  // 连卡片标题与用途说明一起框进来（这一块最需要自带解释），
  // 条目只取前 6 条，多了在图里看不清
  await shootBox(
    `(() => {
      const l = document.getElementById('list').getBoundingClientRect();
      const card = document.getElementById('list').closest('.card').getBoundingClientRect();
      const items = [...document.querySelectorAll('#list .item')].slice(0, 6);
      const last = items.length ? items[items.length - 1].getBoundingClientRect() : l;
      return { left: card.left, top: card.top, right: card.right, bottom: last.bottom };
    })()`,
    '05-差异对照.png',
  );

  // 06 当日分时（1 分钟粒度 + 自算 VWAP + 侧面栏的昨收/今开/最高/最低）
  await b.waitFor(`document.getElementById('intraday-side').textContent.trim().length > 0`,
    { label: '分时就绪', timeoutMs: 60000 }).catch(() => {});
  await shootBox(
    `(() => {
      const c = document.getElementById('intraday-chart').getBoundingClientRect();
      const side = document.getElementById('intraday-side').getBoundingClientRect();
      const card = document.getElementById('intraday-chart').closest('.card').getBoundingClientRect();
      return { left: card.left, top: card.top,
               right: card.right, bottom: Math.max(c.bottom, side.bottom) + 46 };
    })()`,
    '06-当日分时.png',
    { pad: 18 },
  );

  // 07 事件与新闻（SEC 法定事件 + 中英媒体三路合并，带口径声明）
  await b.waitFor(`document.querySelectorAll('#news-list .news-item, #news-list a').length > 0`,
    { label: '新闻就绪', timeoutMs: 60000 }).catch(() => {});
  await shootBox(
    `(() => {
      const card = document.getElementById('news-list').closest('.card').getBoundingClientRect();
      return { left: card.left, top: card.top, right: card.right, bottom: card.bottom };
    })()`,
    '07-事件新闻.png',
    { pad: 18, maxH: 700 },
  );

  // 08 客服问答：这次问的是**买卖类问题** —— 截图要能看出「给四个维度的材料、不给结论」
  //    这件事本身：徽章写着「本次给的是判断材料，不是结论」，
  //    正文按【一、现在什么价】【二、公司挣不挣钱】… 列开。
  //
  //    先切到 NVDA 再问：四个维度都有数据的样子才说明问题。
  //    EVO 是 20-F 外国私人发行人（报 IFRS，不报 us-gaap），它的「公司挣不挣钱」
  //    这一维会是「没取到」—— 那虽然也是如实呈现，但拍出来像功能坏了。
  await b.setInput('#ticker', 'NVDA');
  await b.pressKey('Escape');
  await sleep(200);
  await b.evaluate(`document.getElementById('go').click()`);
  await b.waitFor(`/分析完成|暂时无法对比/.test(document.getElementById('status').textContent)`,
    { label: 'NVDA 分析', timeoutMs: 300000 });
  await sleep(900);
  await b.setInput('#ask-input', `这只股票可以买吗`);
  await b.evaluate(`document.getElementById('ask-go').click()`);
  await b.waitFor(
    `(() => {
      const t = document.getElementById('ask-answer').textContent.trim();
      return t && !t.startsWith('正在取数') && /现在什么价/.test(t);
    })()`,
    { label: '买卖类问答回答', timeoutMs: 180000 },
  );
  await sleep(400);
  await shootBox(el('#ask-card'), '08-客服问答-四个维度.png', { pad: 18, maxH: 1180 });

  // 09 「查了哪些数据」展开的样子：四次工具调用各自的来源与取数时刻。
  //    这一块是这个面板最该被看到的部分 —— 不告诉你数据从哪来的问答，答得再漂亮也不该信。
  await b.evaluate(`document.getElementById('ask-src').open = true`);
  await sleep(300);
  await shootBox(
    `(() => {
      const d = document.getElementById('ask-src').getBoundingClientRect();
      return { left: d.left, top: d.top, right: d.right, bottom: d.bottom };
    })()`,
    '09-取数明细.png',
    { pad: 18, maxH: 780 },
  );

  const rep = b.report();
  console.log(rep.clean ? '✅ 截图过程无运行期错误' : `⚠ 截图过程有错误：${JSON.stringify(rep).slice(0, 400)}`);
} catch (e) {
  console.error(`❌ 截图失败：${e.message}`);
  process.exitCode = 1;
} finally {
  await b.close();
}
