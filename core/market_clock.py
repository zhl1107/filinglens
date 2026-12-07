"""
美股交易时段与「数据新鲜度」判定。

为什么要单独有个模块：一个行情页面如果不告诉用户「数据是哪一刻的」，
再实时也会被当成假数据。这里负责回答三个问题：

  1. 现在美股是什么状态（盘前 / 交易中 / 盘后 / 已收盘 / 周末）
  2. 这个状态下，行情缓存该留多久（开盘时 1 分钟，休市时半小时）
  3. 给前端一句话，说清「K 线最后一根为什么是昨天」

时区用 IANA 库（`zoneinfo` + `tzdata`），自动处理夏令时 —— 美东夏令时
（EDT，UTC-4）和冬令时（EST，UTC-5）差一小时，对应到北京时间分别是
21:30 和 22:30 开盘，硬编码会错半年。

已知限制：不识别美股节假日（元旦 / 独立日 / 感恩节等）。节假日会被判成
「交易中」，此时源站不会更新数据，页面上表现为「最后一根还是上一个交易日」，
不影响数据正确性，只是状态文案不够准。
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta

try:
    from zoneinfo import ZoneInfo

    NY_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - 缺 tzdata 时降级
    NY_TZ = None

# 美东时间的各时段边界
PRE_OPEN = dtime(4, 0)     # 盘前 04:00 起
OPEN = dtime(9, 30)        # 常规交易 09:30
CLOSE = dtime(16, 0)       # 常规交易 16:00 收
POST_CLOSE = dtime(20, 0)  # 盘后到 20:00

STATE_LABEL = {
    "pre": "盘前",
    "open": "交易中",
    "post": "盘后",
    "closed": "已收盘",
    "weekend": "周末休市",
    "unknown": "未知",
}


def now_ny() -> datetime | None:
    """当前美东时间；没有时区库时返回 None。"""
    if NY_TZ is None:
        return None
    return datetime.now(NY_TZ)


def market_state(at: datetime | None = None) -> dict:
    """
    返回美股当前状态。字段：

      state      pre / open / post / closed / weekend / unknown
      label      「交易中」这类中文
      ny_time    美东时间（YYYY-MM-DD HH:MM）
      ny_zone    EDT / EST
      bj_time    北京时间 —— 用户在国内，报这个才有体感
      ttl_hint   建议的行情缓存秒数
      note       给页面用的一句话说明
    """
    n = at or now_ny()

    if n is None:
        return {
            "state": "unknown",
            "label": STATE_LABEL["unknown"],
            "ny_time": "",
            "ny_zone": "",
            "bj_time": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "ttl_hint": 300,
            "note": "未安装时区数据，无法判断交易时段",
        }

    if n.tzinfo is None:
        n = n.replace(tzinfo=NY_TZ)
    else:
        n = n.astimezone(NY_TZ)

    t = n.time()
    weekday = n.weekday()          # 0 = 周一

    if weekday >= 5:
        state = "weekend"
    elif PRE_OPEN <= t < OPEN:
        state = "pre"
    elif OPEN <= t < CLOSE:
        state = "open"
    elif CLOSE <= t < POST_CLOSE:
        state = "post"
    else:
        state = "closed"

    ttl = _ttl_for(state)
    bj = n.astimezone()            # 转到本机时区（国内即北京时间）

    return {
        "state": state,
        "label": STATE_LABEL[state],
        "ny_time": n.strftime("%Y-%m-%d %H:%M"),
        "ny_zone": n.strftime("%Z"),
        "bj_time": bj.strftime("%Y-%m-%d %H:%M"),
        "ttl_hint": ttl,
        # 直接给前端一句人话，省得前端再拼文案
        "note": _note_for(state, n),
    }


def _ttl_for(state: str) -> int:
    """
    行情缓存时长。开盘前后要能尽快看到新的一根 K 线，
    休市时段数据本来就不会变，没必要频繁打源站。
    """
    if state in ("pre", "open", "post"):
        return 60          # 1 分钟
    return 30 * 60         # 30 分钟


def _note_for(state: str, n: datetime) -> str:
    """给页面的一句话，解释「为什么最后一根 K 线是那天」。
    前端会拼成「美股盘前 · K 线最后一根是…」，所以这里不要再重复状态名。"""
    if state == "open":
        # 说准确一点：盘中实时的只有榜单和报价，日 K 要等源站写入当日那一根。
        # 只写「每分钟刷新」会让用户以为图会动，结果盯着不动的 K 线又觉得被骗。
        return "榜单与报价实时刷新；日 K 通常要等收盘后源站才写入当日那一根"
    if state == "pre":
        return "K 线最后一根是上一个交易日收盘"
    if state == "post":
        return "K 线最后一根是今日收盘"
    if state == "weekend":
        return "K 线最后一根是上周五收盘"
    if state == "closed" and n.weekday() < 5 and n.time() >= POST_CLOSE:
        # 工作日 20:00 之后：交易早已结束，最后一根就是今天收盘的那根。
        # 笼统写「最近一个交易日」会让人以为还停在昨天。
        return "K 线最后一根是今日收盘"
    return "K 线最后一根是最近一个交易日收盘"


def next_open_hint(at: datetime | None = None) -> str:
    """
    「距离下次开盘还有多久」——盘前看着最有用。
    只处理到天，不查节假日。
    """
    n = at or now_ny()
    if n is None:
        return ""
    if n.tzinfo is None:
        n = n.replace(tzinfo=NY_TZ)
    else:
        n = n.astimezone(NY_TZ)

    # 关键：差值必须拿「原始时刻 n」去算，不能拿往后推过的日期算。
    # 之前的写法是先把基准挪到次日 00:00 再减 09:30，于是永远算出 9 小时 30 分 ——
    # 盘中实测本该是「约 23 小时 55 分」，页面却显示「约 9 小时 30 分」。
    for offset in range(8):
        day = (n + timedelta(days=offset)).date()
        if (n + timedelta(days=offset)).weekday() >= 5:   # 周末不开盘
            continue
        target = datetime.combine(day, OPEN, tzinfo=NY_TZ)
        mins = int((target - n).total_seconds() // 60)
        if mins <= 0:
            continue          # 今天已开盘，看下一个交易日
        if mins < 60:
            return f"约 {mins} 分钟后开盘"
        if mins < 60 * 24:
            return f"约 {mins // 60} 小时 {mins % 60} 分钟后开盘"
        # 跨周末时会出现 1 天以上，分钟位不能丢 —— 丢了会少报半小时，
        # 页面上「1 天 23 小时」看着精确，其实和真实值差 30 分钟。
        hh, mm = divmod(mins % (60 * 24), 60)
        tail = f"{hh} 小时" + (f" {mm} 分钟" if mm else "")
        return f"约 {mins // (60 * 24)} 天 {tail}后开盘"
    return ""
