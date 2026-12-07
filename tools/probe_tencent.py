# -*- coding: utf-8 -*-
"""探针：腾讯财经（qt.gtimg.cn + web.ifzq.gtimg.cn）能不能接替东财做美股行情。

背景
----
东财两个行情主机（push2his / push2）在本机**完全不可达**（TCP+TLS 都通，
一发 HTTP 请求就被 RST），而东财新闻主机 search-api-web 是通的。
所以分时数据要换源。腾讯这条路实测可达，本探针把结构钉死：

    1. qt.gtimg.cn/q=usNVDA        实时快照（GBK，字段多到需要编号 dump）
    2. .../appstock/app/usMinute/query?code=usNVDA   当日 1 分钟分时
    3. 两者是否支持批量（code=a,b,c）—— 决定要不要"N 只票 N 个请求"
    4. 报价的 36/80 个字段里，哪几个是延长时段（盘前/盘后）

注意：腾讯同样是国内站，必须直连（trust_env=False）。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
HDR = {"User-Agent": UA, "Referer": "https://gu.qq.com/"}

BATCH = ["usNVDA", "usAAPL", "usTSLA", "usBRK.B"]


def sess() -> requests.Session:
    """国内站统一入口：绕开环境变量代理，真直连。"""
    s = requests.Session()
    s.trust_env = False
    return s


def get(url: str, encoding: str | None = None) -> tuple[bool, str]:
    try:
        r = sess().get(url, headers=HDR, timeout=12, proxies={"http": None, "https": None})
        if encoding:
            r.encoding = encoding
        return True, r.text
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def dump_qt() -> None:
    print("=" * 78)
    print("【1】qt.gtimg.cn 实时快照 —— 逐字段编号（GBK）")
    print("-" * 78)
    ok, text = get("https://qt.gtimg.cn/q=usNVDA", encoding="gbk")
    if not ok:
        print("  失败：", text)
        return
    print("  原始（前 200 字）：", text[:200])
    # 形如 v_usNVDA="a~b~c";  用 ~ 切开编号
    body = text.split('="', 1)[-1].rsplit('"', 1)[0]
    parts = body.split("~")
    print(f"  字段数 = {len(parts)}")
    for i, v in enumerate(parts):
        mark = ""
        if i in (1, 2, 3, 4, 5, 6, 30, 31, 32, 33, 34, 35):
            mark = "   <<<"
        print(f"    [{i:>3}] {v!r}{mark}")


def dump_minute() -> None:
    print("=" * 78)
    print("【2】腾讯美股分时 usMinute —— 结构")
    print("-" * 78)
    ok, text = get("https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=usNVDA")
    if not ok:
        print("  失败：", text)
        return
    try:
        d = json.loads(text)
    except Exception as e:  # noqa: BLE001
        print("  非 JSON：", text[:200], e)
        return
    node = (d.get("data") or {}).get("usNVDA") or {}
    print("  顶层键：", list(d.keys()), " code =", d.get("code"), d.get("msg"))
    print("  node 键：", list(node.keys()))
    inner = node.get("data") or {}
    print("  node.data 键：", list(inner.keys()))
    rows = inner.get("data") or []
    print(f"  行数 = {len(rows)}   日期字段 = {inner.get('date')!r}")
    print("  首 3 行：", rows[:3])
    print("  末 3 行：", rows[-3:])
    if rows:
        t0 = rows[0].split()[0]
        t1 = rows[-1].split()[0]
        print(f"  时间跨度：{t0} → {t1}（北京时间，0930 = 美东 09:30）")
        print(f"  每行段数 = {len(rows[0].split())}，首行切分 = {rows[0].split()}")
    qt = node.get("qt") or {}
    print("  node.qt 里的代码：", list(qt.keys()))
    if qt:
        v = qt.get("usNVDA") or []
        print(f"  qt 快照字段数 = {len(v)}，末 6 个 = {v[-6:]}")


def test_batch() -> None:
    print("=" * 78)
    print("【3】批量测试 —— 一次请求多只票")
    print("-" * 78)

    ok, text = get("https://qt.gtimg.cn/q=" + ",".join(BATCH), encoding="gbk")
    print("  qt 批量：", "OK" if ok else "FAIL")
    if ok:
        lines = [x for x in text.split(";") if x.strip()]
        print(f"    返回 {len(lines)} 行（请求 {len(BATCH)} 只）")
        for ln in lines:
            code = ln.split("=", 1)[0].strip()
            body = ln.split('="', 1)[-1].rsplit('"', 1)[0]
            p = body.split("~")
            print(f"    {code:>16}  字段 {len(p):>3}  名={p[1] if len(p) > 1 else '?'} "
                  f"价={p[3] if len(p) > 3 else '?'} 时间={p[30] if len(p) > 30 else '?'}")

    ok, text = get("https://web.ifzq.gtimg.cn/appstock/app/usMinute/query?code=" + ",".join(BATCH))
    print("  usMinute 批量：", "OK" if ok else "FAIL")
    if ok:
        print("    原始前 300 字：", text[:300])
        try:
            d = json.loads(text)
            data = d.get("data") or {}
            print("    data 里的代码：", list(data.keys()))
            for k, v in data.items():
                rows = ((v or {}).get("data") or {}).get("data") or []
                print(f"      {k:>14}: {len(rows)} 行")
        except Exception as e:  # noqa: BLE001
            print("    解析失败：", e)


def main() -> None:
    dump_qt()
    dump_minute()
    test_batch()
    print("=" * 78)


if __name__ == "__main__":
    main()
