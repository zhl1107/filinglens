"""
环境自检脚本 —— 确认三层依赖都能真正跑通。

用法：
    .venv\\Scripts\\python.exe check_env.py

会依次验证：
  1. 依赖能否导入
  2. 能否连上 SEC EDGAR 并列出 10-K
  3. 能否抽出风险因素章节全文
  4. 能否拉行情与财报发布日
"""

from __future__ import annotations

import os
import sys
import traceback

# 国内访问 SEC 与 Yahoo 需要代理，可用环境变量覆盖
PROXY = os.environ.get("FILINGLENS_PROXY", "http://127.0.0.1:7897")
if PROXY:
    os.environ.setdefault("HTTP_PROXY", PROXY)
    os.environ.setdefault("HTTPS_PROXY", PROXY)

TICKER = sys.argv[1] if len(sys.argv) > 1 else "NVDA"


def step(n, title):
    print(f"\n[{n}] {title}")
    print("-" * 58)


def main():
    step(1, "导入依赖")
    try:
        import edgar
        import flask  # noqa: F401
        import yfinance  # noqa: F401

        print(f"  edgartools  {getattr(edgar, '__version__', '未知')}")
        print(f"  flask       {flask.__version__}")
        print(f"  yfinance    {yfinance.__version__}")
        print(f"  python      {sys.version.split()[0]}")
    except Exception:
        traceback.print_exc()
        return 1

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from core import edgar_client, filing_diff, quotes

    step(2, f"连接 SEC EDGAR，列出 {TICKER} 的 10-K")
    try:
        refs = edgar_client.list_filings(TICKER, form="10-K", limit=3)
        if not refs:
            print("  ✗ 没取到 10-K，可能是网络或代码问题")
            return 1
        for r in refs:
            print(f"  {r.form:6} 期间 {r.period:12} 提交 {r.filing_date}  {r.accession}")
    except Exception:
        traceback.print_exc()
        print("\n  提示：SEC 直连在部分网络下不可用，请确认代理是否开启")
        return 1

    step(3, "抽取风险因素章节（Item 1A）")
    try:
        text = edgar_client.get_section(TICKER, refs[0].accession, "risk_factors")
        if not text:
            print("  ✗ 该文件没有抽到风险因素")
            secs = edgar_client.available_sections(TICKER, refs[0].accession)
            print(f"  该文件实际可用章节：{secs}")
            return 1
        paras = filing_diff.split_paragraphs(text)
        print(f"  全文长度 {len(text):,} 字符，切出 {len(paras)} 句")
        print(f"  首段预览：{filing_diff.preview(paras[0], 120) if paras else '（空）'}")
    except Exception:
        traceback.print_exc()
        return 1

    step(4, "跨期差异检测（两期对比）")
    try:
        # get_latest_two 现在返回 (SectionPair | None, 失败原因)，
        # 不再是 (older, old_text, newer, new_text) 四元组 —— 这样调用方
        # 能拿到「为什么没有可比的两期」而不是只有一个 None。
        pair, why = edgar_client.get_latest_two(TICKER, section="risk_factors")
        if pair is None:
            print(f"  ✗ 不足两期可对比：{why}")
            return 1
        result = filing_diff.diff_texts(pair.old_text, pair.new_text)
        s = result.stats
        print(f"  对比 {pair.older.period or pair.older.filing_date} → "
              f"{pair.newer.period or pair.newer.filing_date}（{pair.form}）")
        print(f"  上期 {s['old_total']} 句 → 本期 {s['new_total']} 句")
        print(f"  新增 {s['added']} · 删除 {s['removed']} · 改动 {s['modified']} · 未变 {s['unchanged']}")
        if result.modified:
            m = result.modified[0]
            print(f"\n  改动最大的一条（相似度 {m.similarity}）：")
            print(f"    旧：{filing_diff.preview(m.old_text, 150)}")
            print(f"    新：{filing_diff.preview(m.new_text, 150)}")
    except Exception:
        traceback.print_exc()
        return 1

    step(5, "行情与财报发布日")
    try:
        df = quotes.get_price_history(TICKER, period="6mo")
        print(f"  日线 {len(df)} 根" + (f"，最新 {df['date'].iloc[-1]} 收 {df['close'].iloc[-1]:.2f}" if len(df) else ""))
        dates = quotes.get_earnings_dates(TICKER)
        print(f"  财报发布日 {len(dates)} 个：{dates[:4]}")
        if len(df) == 0:
            print("  △ 行情为空，通常是代理未生效或被限流（不影响差异检测主流程）")
    except Exception:
        print("  △ 行情层失败，不影响差异检测主流程")
        traceback.print_exc()

    print("\n" + "=" * 58)
    print(" 自检通过，可以启动应用：python app.py")
    print("=" * 58)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
