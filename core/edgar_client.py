"""
一、SEC EDGAR 数据层

用 edgartools 封装三件事：
  1. 拉公司 → 列出它的 10-K / 10-Q
  2. 从某一份文件里抽指定章节的全文（风险因素 / MD&A / 业务描述）
  3. 把抽出来的文本缓存到本地，避免重复请求

注意：SEC 要求每个请求都带身份标识（User-Agent），格式是「名称 邮箱」。
身份写错或为空会被限流，见 EDGAR_IDENTITY。
"""

from __future__ import annotations

import os
import re
import warnings
from dataclasses import dataclass, asdict
from pathlib import Path

# ---------- 路径与身份配置 ----------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
SECTION_CACHE = DATA_DIR / "sections"
SECTION_CACHE.mkdir(parents=True, exist_ok=True)

# edgartools 默认把缓存写到 ~/.edgar，容易和别的项目打架。
# 这里改到项目自己的 data/edgar 下，整个项目自包含、好清理。
EDGAR_DATA_DIR = DATA_DIR / "edgar"
EDGAR_DATA_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("EDGAR_LOCAL_DATA_DIR", str(EDGAR_DATA_DIR))

# edgartools 的 HTTP 磁盘缓存会在每次请求前后创建 / 删除锁文件。
# 我们自己已经按章节做了落盘缓存，这一层收益很小，
# 而它对文件系统的写删一旦出问题（权限、杀软、沙箱、并发），
# 会把一次正常的请求直接打挂。所以默认关掉，需要时用环境变量打开。
_EDGAR_HTTP_CACHE = os.environ.get("FILINGLENS_EDGAR_HTTP_CACHE", "0") not in ("0", "", "false", "False")

# 请改成你自己的邮箱，否则可能被 SEC 限流
EDGAR_IDENTITY = os.environ.get(
    "EDGAR_IDENTITY",
    "FilingLens Research contact@example.com",
)

# SEC 官方建议不超过 10 请求/秒，edgartools 内部已做限速

# ---------------------------------------------------------------------
# 表格类型 → 章节键名
#
# 同样一段内容，在不同表格里 edgartools 给的键名完全不同：
#   10-K（美国本土公司）用 friendly name：risk_factors / management_discussion / business
#   20-F（外国私人发行人：阿里、台积电、诺和诺德、Evotec…）用 Item 编号：
#       Item 3.D 风险因素 / Item 5 管理层讨论 / Item 4 公司信息
# 不映射的话，20-F 公司会一律「抽不到章节」。
# ---------------------------------------------------------------------

FORM_SECTIONS: dict[str, dict[str, list[str]]] = {
    "10-K": {
        "risk_factors": ["risk_factors", "item_1a"],
        "management_discussion": ["management_discussion", "item_7"],
        "business": ["business", "item_1"],
    },
    "20-F": {
        # "part_i::3" 表示：取 part_i 这一大块，再按 "Item 3." 标题二次切分。
        # 老一些的 20-F 常出现「整个 Part I 没被切成独立 Item」，
        # 风险因素就埋在这一大块里，必须自己切。
        "risk_factors": ["item_3", "Item 3", "part_i::3"],
        "management_discussion": ["item_5", "Item 5", "part_i::5"],
        "business": ["item_4", "Item 4", "part_i::4"],
    },
    "10-Q": {
        "risk_factors": ["risk_factors", "item_1a"],
        "management_discussion": ["management_discussion", "item_2"],
        "business": ["business", "item_1"],
    },
}

# "Item 3." / "Item 3:" / "Item 16A." 这类小节标题
_ITEM_HEAD = re.compile(r"^[ \t]*Item[ \t]+(\d+[A-Z]?)[ \t]*[\.\:：]", re.I | re.M)


def _slice_by_item(blob: str, item: str) -> str | None:
    """
    从一整块文本里切出 "Item N" 到下一个 "Item M" 之间的内容。

    同一块里标题会出现多次（开头的目录 + 正文），所以取**最长**的那一段 ——
    目录里的条目通常只有一行，正文段落长得多。
    """
    marks = [(m.start(), m.group(1).upper()) for m in _ITEM_HEAD.finditer(blob)]
    if not marks:
        return None

    wanted = item.upper()
    best: str | None = None
    for i, (pos, name) in enumerate(marks):
        if name != wanted:
            continue
        end = marks[i + 1][0] if i + 1 < len(marks) else len(blob)
        chunk = blob[pos:end].strip()
        if best is None or len(chunk) > len(best):
            best = chunk
    return best or None

# 年报按优先级尝试：美国本土公司报 10-K，外国私人发行人报 20-F。
# 覆盖了两类之后，NASDAQ/NYSE/AMEX 上绝大多数有年报的公司都能分析。
ANNUAL_FORMS: tuple[str, ...] = ("10-K", "20-F")

# 中文名，用于拼错误提示
SECTION_LABELS = {
    "risk_factors": "风险因素",
    "management_discussion": "管理层讨论",
    "business": "业务描述",
}


def resolve_section_keys(form: str, section: str) -> list[str]:
    """把语义化的 section 名翻译成该表格类型下的候选键名。"""
    table = FORM_SECTIONS.get(form)
    if table:
        return table.get(section) or [section]
    return [section]

_identity_ready = False


def ensure_identity() -> None:
    """初始化 edgartools：设置 SEC 身份标识，并按需关闭它自带的 HTTP 磁盘缓存。"""
    global _identity_ready
    if _identity_ready:
        return

    from edgar import set_identity

    set_identity(EDGAR_IDENTITY)

    if not _EDGAR_HTTP_CACHE:
        try:
            import edgar.httpclient as _hc

            _hc.HTTP_MGR = _hc.get_http_mgr(
                cache_enabled=False,
                request_per_sec_limit=_hc.get_edgar_rate_limit_per_sec(),
            )
        except Exception:
            # 关不掉缓存也不是致命问题，退化成「用缓存」继续跑
            pass

    _identity_ready = True


# ---------- 数据结构 ----------


@dataclass
class FilingRef:
    """一份申报文件的引用信息。"""

    ticker: str
    form: str
    accession: str
    filing_date: str
    period: str

    def to_dict(self) -> dict:
        return asdict(self)


# ---------- 对外接口 ----------


def list_filings(ticker: str, form: str = "10-K", limit: int = 3) -> list[FilingRef]:
    """
    列出某公司最近若干份指定类型的申报文件，按时间倒序。

    拉不到就返回空列表 —— 这层是数据获取，失败应该让上层拿到「没数据」，
    而不是把异常一路甩到 HTTP 层变成 500 / 空响应。
    """
    try:
        ensure_identity()
        from edgar import Company

        company = Company(ticker.upper())
        filings = company.get_filings(form=form)
    except Exception:
        return []

    result: list[FilingRef] = []
    try:
        for f in filings.head(limit):
            result.append(
                FilingRef(
                    ticker=ticker.upper(),
                    form=f.form,
                    accession=str(f.accession_number),
                    filing_date=str(f.filing_date),
                    period=str(getattr(f, "period_of_report", "") or ""),
                )
            )
    except Exception:
        return result
    return result


def get_cik(ticker: str) -> int | None:
    """代码 → SEC 的 CIK。取不到返回 None。"""
    try:
        ensure_identity()
        from edgar import Company

        return int(Company(ticker.upper()).cik)
    except Exception:
        return None


# submissions JSON 的落盘缓存。SEC 的 8-K 法定 4 个工作日内提交，
# 所以「有没有新事件」这件事用半小时的粒度看完全够，不必每次问答都去拉。
_SUB_CACHE = DATA_DIR / "submissions"
_SUB_CACHE.mkdir(parents=True, exist_ok=True)
_SUB_TTL = int(os.environ.get("FILINGLENS_SUB_TTL", "1800"))


def _submissions(ticker: str) -> dict | None:
    """
    取某公司的 submissions JSON（带 30 分钟落盘缓存）。

    为什么不用 edgartools 的 filings 列表：那份数据里**没有 Item 编号**。
    而 8-K 的信息量几乎全在 Item 编号里 —— `2.02` 是业绩发布、`5.02` 是高管变动、
    `1.03` 是破产、`3.01` 是退市风险通知。只给「某天有一份 8-K」，
    等于什么都没说。

    data.sec.gov 这份 JSON 的 `filings.recent.items` 字段直接给出
    `"2.02,9.01"` 这样的字符串，**一次请求拿全最近 1000 份**，
    不用逐份抓正文。这是性价比最高的一个官方接口。
    """
    import json
    import time

    cik = get_cik(ticker)
    if not cik:
        return None

    path = _SUB_CACHE / f"{ticker.upper()}-{cik}.json"
    try:
        if path.exists() and time.time() - path.stat().st_mtime < _SUB_TTL:
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass

    try:
        from core import http as _http

        r = _http.get(
            f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
            headers={"User-Agent": EDGAR_IDENTITY, "Accept-Encoding": "gzip, deflate"},
            timeout=25,
            overseas=True,      # SEC 直连也通，但走代理更稳（而且不受环境变量代理摆布）
            retries=1,
        )
        if r.status_code != 200:
            return None
        data = r.json()
    except Exception:
        return None

    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return data


def recent_events(ticker: str, forms: tuple[str, ...] = ("8-K", "6-K"),
                  limit: int = 12) -> list[dict]:
    """
    近期「公司层面的重大事件」—— 直接来自 SEC 的当期报告，带 Item 编号。

    这一层刻意只做「取回事实」，不做任何解读：Item 编号是法定的，
    它说什么就是什么。至于那是好消息还是坏消息，不在这一层的职责里。
    """
    data = _submissions(ticker)
    rec = ((data or {}).get("filings") or {}).get("recent") or {}
    if not rec:
        return []

    cik = get_cik(ticker) or 0
    keys = ("form", "filingDate", "reportDate", "items", "accessionNumber",
            "primaryDocument", "primaryDocDescription")
    cols = {k: (rec.get(k) or []) for k in keys}
    n = max((len(v) for v in cols.values()), default=0)

    out: list[dict] = []
    for i in range(n):
        form = (cols["form"][i] if i < len(cols["form"]) else "") or ""
        if form not in forms:
            continue
        acc = (cols["accessionNumber"][i] if i < len(cols["accessionNumber"]) else "") or ""
        doc = (cols["primaryDocument"][i] if i < len(cols["primaryDocument"]) else "") or ""
        items = [x.strip() for x in
                 ((cols["items"][i] if i < len(cols["items"]) else "") or "").split(",")
                 if x.strip()]
        out.append({
            "form": form,
            "date": cols["filingDate"][i] if i < len(cols["filingDate"]) else "",
            "period": cols["reportDate"][i] if i < len(cols["reportDate"]) else "",
            "items": items,
            "accession": acc,
            "description": (cols["primaryDocDescription"][i]
                            if i < len(cols["primaryDocDescription"]) else "") or "",
            "url": (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                    f"{acc.replace('-', '')}/{doc}") if (cik and acc and doc) else "",
        })
        if len(out) >= limit:
            break
    return out


def _cache_path(ticker: str, accession: str, section: str) -> Path:
    safe_acc = accession.replace("/", "_")
    return SECTION_CACHE / f"{ticker.upper()}_{safe_acc}_{section}.txt"


def _read_section(report, sections: dict, key: str) -> str | None:
    """按一个键名取章节正文，先试属性（10-K 的友好名走这条），再查 sections 字典。"""
    candidate = None
    with warnings.catch_warnings():
        # edgartools 对「这份文件里没有 Item N」会打 FutureWarning，
        # 那是它的提示不是我们的问题，别让它刷屏
        warnings.simplefilter("ignore")
        try:
            candidate = getattr(report, key, None)
        except Exception:
            candidate = None

    if candidate:
        return str(candidate)

    obj = sections.get(key)
    if obj is None:
        # 键名大小写在不同表格里不统一（item_3 / Item 3），退一步不区分大小写找
        low = key.lower()
        for k, v in sections.items():
            if str(k).lower() == low:
                obj = v
                break
    if obj is None:
        return None
    try:
        text = obj.text() if hasattr(obj, "text") else str(obj)
    except Exception:
        return None
    return str(text) if text and str(text).strip() else None


def _extract_section(report, sections: dict, key: str) -> str | None:
    """
    支持两种键名：
      普通键      —— item_3 / risk_factors
      "base::item" —— 取 base 那一大块，再按 "Item N." 二次切分
    """
    if "::" in key:
        base, item = key.split("::", 1)
        blob = _read_section(report, sections, base)
        return _slice_by_item(blob, item) if blob else None
    return _read_section(report, sections, key)


def get_section(
    ticker: str,
    accession: str,
    section: str = "risk_factors",
    form: str = "10-K",
    use_cache: bool = True,
) -> str | None:
    """
    抽取指定章节的全文。

    section 是**语义名**（与表格类型无关）：
      risk_factors           风险因素（10-K 的 Item 1A / 20-F 的 Item 3.D）
      management_discussion  管理层讨论（10-K 的 Item 7 / 20-F 的 Item 5）
      business               业务描述（10-K 的 Item 1 / 20-F 的 Item 4）

    内部会按 FORM_SECTIONS 翻译成该表格类型下真正可用的键名，逐个尝试。
    返回纯文本；文件里没有该章节时返回 None。
    """
    cache_file = _cache_path(ticker, accession, section)
    if use_cache and cache_file.exists():
        try:
            text = cache_file.read_text(encoding="utf-8")
            if text.strip():
                return text
        except Exception:
            pass  # 缓存读坏了就当没缓存，重新去 SEC 拉

    ensure_identity()
    from edgar import Company

    company = Company(ticker.upper())
    target = None
    for f in company.get_filings(form=form):
        if str(f.accession_number) == accession:
            target = f
            break
    if target is None:
        return None

    report = target.obj()
    sections = getattr(report, "sections", {}) or {}

    text = None
    for key in resolve_section_keys(form, section):
        got = _extract_section(report, sections, key)
        if got and got.strip():
            text = got
            break

    text = (text or "").strip()
    if use_cache and text:
        try:
            cache_file.write_text(text, encoding="utf-8")
        except Exception:
            pass  # 缓存只是加速层，写不进去不影响本次返回
    return text or None


@dataclass
class SectionPair:
    """同一个章节的两个期间，用于跨期比对。"""

    older: FilingRef
    old_text: str
    newer: FilingRef
    new_text: str
    form: str

    def to_dict(self) -> dict:
        return {
            "form": self.form,
            "filing_old": self.older.to_dict(),
            "filing_new": self.newer.to_dict(),
        }


def get_latest_two(
    ticker: str,
    section: str = "risk_factors",
    form: str | None = None,
) -> tuple[SectionPair | None, str]:
    """
    取最近两期同一章节，用于跨期比对。

    返回 (结果, 失败原因)。成功时原因是空串；失败时结果为空、原因是一句
    可以直接展示给用户的中文说明 —— 比起笼统的「没找到」，用户更需要知道
    到底是没有年报、只有一期、还是这份文件里就没这个章节。

    form 传 None（默认）时按 ANNUAL_FORMS 依次尝试：先 10-K，没有年报就退到
    20-F，这样美国本土公司和外国私人发行人（阿里 / 台积电 / Evotec…）都能覆盖。
    """
    ticker = ticker.upper()
    forms = (form,) if form else ANNUAL_FORMS
    label = SECTION_LABELS.get(section, section)

    tried: list[str] = []
    partial: list[str] = []

    for f in forms:
        refs = list_filings(ticker, form=f, limit=2)
        tried.append(f)

        if not refs:
            continue

        if len(refs) < 2:
            partial.append(f"{ticker} 只申报过 1 期 {f}（{refs[0].filing_date}），没有上一期可比")
            continue

        newer, older = refs[0], refs[1]

        # 新旧两期并行抽取 —— 单期要下载并解析整份年报，串行就是两倍等待
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_new = pool.submit(get_section, ticker, newer.accession, section, f)
            fut_old = pool.submit(get_section, ticker, older.accession, section, f)
            try:
                new_text = fut_new.result()
            except Exception:
                new_text = None
            try:
                old_text = fut_old.result()
            except Exception:
                old_text = None

        if not new_text or not old_text:
            missing = []
            if not old_text:
                missing.append(f"上一期 {older.filing_date}")
            if not new_text:
                missing.append(f"本期 {newer.filing_date}")
            partial.append(
                f"{ticker} 的 {f} 里抽不到「{label}」章节"
                f"（{'、'.join(missing)} 为空，少数公司用自定义格式组织该章节）"
            )
            continue

        return SectionPair(older, old_text, newer, new_text, f), ""

    # 走到这里说明所有候选表格类型都没成
    if partial:
        return None, "；".join(partial)

    return (
        None,
        f"SEC 上没有找到 {ticker} 的 10-K 或 20-F 年报。"
        "常见原因：该标的是 ETF / 指数 / 基金，或只在 OTC 场外交易，"
        "这类标的没有定期年报可做跨期对比（行情仍可正常查看）。",
    )


def available_sections(ticker: str, accession: str, form: str = "10-K") -> list[str]:
    """列出某份文件里实际存在的章节名，用于调试。"""
    ensure_identity()
    from edgar import Company

    company = Company(ticker.upper())
    target = None
    for f in company.get_filings(form=form):
        if str(f.accession_number) == accession:
            target = f
            break
    if target is None:
        return []

    report = target.obj()
    sections = getattr(report, "sections", {}) or {}
    return sorted(sections.keys())
