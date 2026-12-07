/**
 * 极简 CDP 驱动（无外部依赖，用 Node 22 内置的全局 WebSocket）。
 * 仅用于本地验证 UI 与截图，不属于交付物。
 *
 * 用法：
 *   import { Browser } from './cdp.mjs';
 *   const b = await Browser.launch();
 *   await b.goto('http://localhost:5173');
 *   await b.screenshot('shot.png');
 *   await b.close();
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export class Browser {
  constructor(proc, ws, events) {
    this.proc = proc;
    this.ws = ws;
    this.events = events; // { console: [], exceptions: [], failedRequests: [] }
    this._id = 0;
    this._pending = new Map();
    ws.addEventListener('message', (ev) => this._onMessage(ev.data));
  }

  _onMessage(raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }

    if (msg.id !== undefined) {
      const p = this._pending.get(msg.id);
      if (p) {
        this._pending.delete(msg.id);
        if (msg.error) p.reject(new Error(`${msg.error.message || 'CDP error'} (${JSON.stringify(msg.error)})`));
        else p.resolve(msg.result);
      }
      return;
    }

    // 事件
    if (msg.method === 'Runtime.consoleAPICalled') {
      const text = (msg.params.args || [])
        .map((a) => a.value ?? a.description ?? a.type)
        .join(' ');
      this.events.console.push({ type: msg.params.type, text, url: '' });
    } else if (msg.method === 'Runtime.exceptionThrown') {
      const d = msg.params.exceptionDetails || {};
      this.events.exceptions.push({
        text: d.exception?.description || d.text || 'unknown exception',
        url: d.url,
        line: d.lineNumber,
      });
    } else if (msg.method === 'Log.entryAdded') {
      const e = msg.params.entry;
      // 带上 url —— 浏览器里可能同时开着别的站点，它们的报错不该算我们的
      if (e.level === 'error') {
        this.events.console.push({ type: 'log-error', text: e.text, url: e.url || '' });
      }
    } else if (msg.method === 'Page.frameNavigated') {
      if (!msg.params.frame.parentId) this.events.navigations.push(msg.params.frame.url);
    } else if (msg.method === 'Network.loadingFailed') {
      this.events.failedRequests.push(msg.params.errorText || 'loading failed');
    }
  }

  send(method, params = {}) {
    const id = (this._id += 1);
    return new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
      setTimeout(() => {
        if (this._pending.has(id)) {
          this._pending.delete(id);
          reject(new Error(`CDP timeout: ${method}`));
        }
      }, 30_000);
    });
  }

  /** 在页面里执行 JS，返回可序列化结果 */
  async evaluate(expression) {
    const res = await this.send('Runtime.evaluate', {
      expression: `(async () => { return (${expression}); })()`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (res.exceptionDetails) {
      throw new Error(`页面 JS 异常: ${res.exceptionDetails.exception?.description || res.exceptionDetails.text}`);
    }
    return res.result?.value;
  }

  async goto(url, { waitMs = 1500 } = {}) {
    // 记住被测页面的 host，后面用来把别的标签页的日志过滤掉
    try {
      this.host = new URL(url).host;
    } catch { /* ignore */ }
    await this.send('Page.navigate', { url });
    await sleep(waitMs);
    await this.waitForLoad({ timeoutMs: 15_000 });
  }

  /** 轮询 document.readyState，避免依赖 networkidle（SSE 长连接永远不会 idle） */
  async waitForLoad({ timeoutMs = 15_000 } = {}) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const ready = await this.evaluate(`document.readyState`).catch(() => null);
      if (ready === 'complete' || ready === 'interactive') return true;
      await sleep(150);
    }
    return false;
  }

  /** 轮询直到条件成立 */
  async waitFor(expression, { timeoutMs = 30_000, intervalMs = 250, label = 'condition' } = {}) {
    const deadline = Date.now() + timeoutMs;
    let last;
    while (Date.now() < deadline) {
      last = await this.evaluate(expression).catch((e) => `ERR:${e.message}`);
      if (last === true) return true;
      await sleep(intervalMs);
    }
    throw new Error(`等待超时（${label}，最后结果 ${JSON.stringify(last)}）`);
  }

  /** 设置输入框的值并触发 Vue 的 v-model（Vue 监听 input 事件） */
  async setInput(selector, value) {
    return this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, ${JSON.stringify(value)});
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.focus();
      return true;
    })()`);
  }

  async click(selector) {
    return this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      el.click();
      return true;
    })()`);
  }

  /** 点击包含指定文本的元素（用于按钮文案定位） */
  async clickByText(selector, text) {
    return this.evaluate(`(() => {
      const els = [...document.querySelectorAll(${JSON.stringify(selector)})];
      const el = els.find((e) => (e.textContent || '').includes(${JSON.stringify(text)}));
      if (!el) return false;
      el.click();
      return true;
    })()`);
  }

  /** 发一个真实按键（走 CDP 输入层，比合成事件更接近真人） */
  async pressKey(key, { code, windowsVirtualKeyCode } = {}) {
    const map = {
      Enter: { code: 'Enter', vk: 13, text: '\r' },
      Escape: { code: 'Escape', vk: 27 },
    };
    const info = map[key] || { code: key, vk: 0 };
    const base = {
      key,
      code: code || info.code,
      windowsVirtualKeyCode: windowsVirtualKeyCode || info.vk,
      nativeVirtualKeyCode: windowsVirtualKeyCode || info.vk,
    };
    await this.send('Input.dispatchKeyEvent', { type: 'keyDown', ...base, text: info.text });
    await this.send('Input.dispatchKeyEvent', { type: 'keyUp', ...base });
  }

  /** 截图到文件；fullPage 时按整页高度截 */
  async screenshot(outPath, { fullPage = false } = {}) {
    let clip;
    if (fullPage) {
      const m = await this.send('Page.getLayoutMetrics');
      const size = m.cssContentSize || m.contentSize;
      clip = { x: 0, y: 0, width: size.width, height: size.height, scale: 1 };
    }
    const res = await this.send('Page.captureScreenshot', {
      format: 'png',
      captureBeyondViewport: fullPage,
      ...(clip ? { clip } : {}),
    });
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    fs.writeFileSync(outPath, Buffer.from(res.data, 'base64'));
    return outPath;
  }

  async close() {
    try {
      this.ws.close();
    } catch { /* ignore */ }
    try {
      this.proc.kill();
    } catch { /* ignore */ }
    await sleep(400);
  }

  /* ------------------------------ 启动 ------------------------------ */

  static async launch({ width = 1440, height = 900, headless = true } = {}) {
    if (!fs.existsSync(EDGE)) throw new Error(`找不到 Edge：${EDGE}`);

    // 每次用随机端口。固定端口会被上一轮没退干净的 Edge 占着，
    // 这时新进程连不上调试端口，`/json/list` 返回的是**别的浏览器实例**的
    // 标签页，于是断言全都在一个陌生页面上跑，报一堆莫名其妙的 null 错误。
    const PORT = 9300 + Math.floor(Math.random() * 600);

    const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'maac-edge-'));
    const args = [
      `--remote-debugging-port=${PORT}`,
      `--user-data-dir=${userDataDir}`,
      `--window-size=${width},${height}`,
      '--disable-gpu',
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-extensions',
      '--disable-features=Translate,MediaRouter',
      '--hide-scrollbars',
      '--force-device-scale-factor=1',
      '--force-color-profile=srgb',
      '--disable-background-timer-throttling',
      'about:blank',
    ];
    if (headless) args.unshift('--headless=new');

    const proc = spawn(EDGE, args, { stdio: 'ignore', windowsHide: true });

    // 等 CDP 端口就绪，并认领「我们自己的」那个标签页
    let target = null;
    let seen = [];
    const deadline = Date.now() + 25_000;
    while (Date.now() < deadline) {
      try {
        const res = await fetch(`http://127.0.0.1:${PORT}/json/list`);
        const list = await res.json();
        const pages = list.filter((t) => t.type === 'page' && t.webSocketDebuggerUrl);
        seen = pages.map((t) => t.url);
        // 只要 about:blank —— 新实例的初始页就是这个；
        // 别人的页面（比如已经在跑的开发工具）不会是这个 url
        target = pages.find((t) => t.url === 'about:blank') || null;
        if (target) break;
      } catch { /* 还没起来 */ }
      await sleep(300);
    }
    if (!target) {
      proc.kill();
      throw new Error(
        `Edge CDP 端口未就绪，或没找到空白标签页（端口 ${PORT}，看到 ${JSON.stringify(seen)}）`,
      );
    }

    const ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      ws.addEventListener('open', resolve, { once: true });
      ws.addEventListener('error', () => reject(new Error('WebSocket 连接失败')), { once: true });
    });

    const events = { console: [], exceptions: [], failedRequests: [], navigations: [] };
    const browser = new Browser(proc, ws, events);
    browser.port = PORT;

    await browser.send('Page.enable');
    await browser.send('Runtime.enable');
    await browser.send('Log.enable');
    await browser.send('Network.enable');
    await browser.send('Emulation.setDeviceMetricsOverride', {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: false,
    });

    return browser;
  }

  /** 打印收集到的错误，返回是否"干净" */
  report() {
    const mine = (e) => !e.url || !this.host || e.url.includes(this.host);
    const errors = this.events.console
      .filter((c) => ['error', 'log-error', 'assert'].includes(c.type))
      .filter(mine);
    const exceptions = this.events.exceptions;
    const failed = this.events.failedRequests.filter(
      // 前端探测后端失败时的请求属于预期（故障注入场景），单独标注
      (t) => !/favicon/i.test(t),
    );
    const foreign = this.events.console
      .filter((c) => ['error', 'log-error', 'assert'].includes(c.type))
      .filter((c) => !mine(c));
    const clean = errors.length === 0 && exceptions.length === 0;
    return { clean, errors, exceptions, failed, foreign, navigations: this.events.navigations };
  }
}
