"""包装班出勤日历（阶段 53 / 54）。

把「第 N 个出勤日」映射到自然日期，供排程器（packaging.py）与负荷分析
（analysis.py）共用，保证两边口径一致。

阶段 54 起日历分两层：
- 总日历 `capacity.calendar`：全厂默认规则（每周/每月） + 全厂节假日 / 补班日；
- 班组日历 `capacity.by_mode[方式].calendar`：默认跟随总日历，可改为单独按周/按月，
  并可追加本班组额外的放假日 / 补班日。

基础规则两种：
- WEEKLY：按每周出勤日（默认周一~周六=单休，休周日）；workdays_per_week 控制天数，
  weekly_days 为具体星期几（0=周一 ... 6=周日），后者优先。
- MONTHLY：按每月出勤日期（日号 1-31 列表，如 [1,2,3,4,5,6,8,...]）。

节假日 / 补班日写完整日期，支持跨月、跨年的连续区间：
  "2026-10-01~2026-10-08, 2026-12-28~2027-01-03, 2027-02-06"
优先级（高 → 低）：班组补班 → 班组放假 → 总日历补班 → 总日历放假 → 基础规则。
即总日历节假日对全部班组生效，班组可用自己的补班日把某天改回出勤。
"""
import datetime as dt
import re

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RANGE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*(?:~|～|…|\.\.|\-\-)\s*(\d{4}-\d{2}-\d{2})$")
MAX_SPAN_DAYS = 3660  # 单个区间最多约 10 年，防误输入把扫描拖死


def parse_dates(value, label="日期"):
    """把字符串/列表规整为 ['YYYY-MM-DD', ...]，支持逗号/分号/换行分隔与区间。

    区间写法：2026-10-01~2026-10-08（也接受 .. / -- / ～）。
    跨月、跨年直接写两个完整日期即可；季节性每年重复的假期不做隐式推断，
    按年份逐条写，避免跨年区间被误解。
    """
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        parts = []
        for v in value:
            parts.extend(re.split(r"[,，;；\n\r]+", str(v or "")))
    else:
        parts = re.split(r"[,，;；\n\r]+", str(value))
    out = []
    for raw in parts:
        p = str(raw or "").strip()
        if not p:
            continue
        a, b = p, None
        m = _RANGE_RE.match(p)
        if m:
            a, b = m.group(1), m.group(2)
        if not _DATE_RE.match(a) or (b and not _DATE_RE.match(b)):
            raise ValueError("%s格式错误：%s（应写 2026-10-01 或 2026-10-01~2026-10-08）" % (label, p))
        try:
            d1 = dt.date.fromisoformat(a)
            d2 = dt.date.fromisoformat(b) if b else d1
        except ValueError as ex:
            raise ValueError("%s格式错误：%s" % (label, p)) from ex
        if d2 < d1:
            raise ValueError("%s区间结束早于开始：%s" % (label, p))
        if (d2 - d1).days + 1 > MAX_SPAN_DAYS:
            raise ValueError("%s区间超过 %d 天：%s" % (label, MAX_SPAN_DAYS, p))
        out.extend((d1 + dt.timedelta(days=i)).isoformat() for i in range((d2 - d1).days + 1))
    return sorted(set(out))


def fmt_dates(dates):
    """把日期列表压缩回紧凑字符串，连续日期写成 a~b，便于配置与页面展示。"""
    ds = parse_dates(dates)
    if not ds:
        return ""
    runs, start = [], ds[0]
    prev = dt.date.fromisoformat(ds[0])
    for s in ds[1:]:
        d = dt.date.fromisoformat(s)
        if (d - prev).days == 1:
            prev = d
            continue
        runs.append((start, prev.isoformat()))
        start, prev = s, d
    runs.append((start, prev.isoformat()))
    return ", ".join(a if a == b else "%s~%s" % (a, b) for a, b in runs)


def _raw_cal(cap):
    return ((cap or {}).get("calendar") or {})


def _rule_config(cal):
    """只规整基础规则（每周/每月），不带节假日。"""
    mode = str(cal.get("mode") or "WEEKLY").upper()
    if mode not in ("WEEKLY", "MONTHLY"):
        mode = "WEEKLY"
    try:
        ppw = int(cal.get("workdays_per_week") or 6)
    except (TypeError, ValueError):
        ppw = 6
    ppw = max(1, min(7, ppw))
    weekly = cal.get("weekly_days")
    if not isinstance(weekly, list) or not weekly:
        weekly = list(range(ppw))          # 默认周一到周 ppw 天出勤
    else:
        try:
            weekly = sorted({max(0, min(6, int(x))) for x in weekly})
        except (TypeError, ValueError):
            weekly = list(range(ppw))
    monthly = cal.get("monthly_dates")
    if not isinstance(monthly, list) or not monthly:
        monthly = []
    else:
        try:
            monthly = sorted({max(1, min(31, int(x))) for x in monthly})
        except (TypeError, ValueError):
            monthly = []
    return {"mode": mode, "workdays_per_week": ppw,
            "weekly_days": weekly, "monthly_dates": monthly}


def cal_config(cap):
    """兼容旧调用：只规整某组自己的日历（不合并总日历的节假日）。"""
    cal = _raw_cal(cap)
    out = _rule_config(cal)
    out["follow_global"] = bool(cal.get("follow_global", False))
    out["holidays"] = sorted(set(_clean_dates(cal.get("holidays"))))
    out["makeups"] = sorted(set(_clean_dates(cal.get("makeups"))))
    return out


def _clean_dates(value):
    """已规整好的列表直接用；字符串再做一次宽松解析（坏数据不炸服务）。"""
    if isinstance(value, (list, tuple, set)):
        return [str(x) for x in value if _DATE_RE.match(str(x or ""))]
    try:
        return parse_dates(value)
    except ValueError:
        return []


def resolve_config(cap, mode=None):
    """返回某班组的最终日历（合并总日历 + 班组差异）。

    cap 为整个 capacity 配置；mode 为空表示取总日历本身。
    老配置里班组日历写了 mode/weekly_days 且没有 follow_global 字段时，
    视为「单独设置」，保持原有行为不回退到总日历。
    """
    top = _raw_cal(cap)
    global_cfg = _rule_config(top)
    gh = sorted(set(_clean_dates(top.get("holidays"))))
    gm = sorted(set(_clean_dates(top.get("makeups"))))
    if not mode:
        out = dict(global_cfg)
        out.update({"follow_global": False, "holidays": gh, "makeups": gm})
        return out
    group = (((cap or {}).get("by_mode") or {}).get(mode) or {}).get("calendar") or {}
    follow = group.get("follow_global")
    if follow is None:
        follow = not any(k in group for k in ("mode", "workdays_per_week", "weekly_days", "monthly_dates"))
    follow = bool(follow)
    out = dict(global_cfg) if follow else _rule_config(group)
    bh = sorted(set(_clean_dates(group.get("holidays"))))
    bm = sorted(set(_clean_dates(group.get("makeups"))))
    out.update({"follow_global": follow,
                "holidays": sorted(set(gh) | set(bh)),
                "makeups": sorted(set(gm) | set(bm))})
    return out


def is_workday(day, cfg):
    """day 是否出勤；节假日 / 补班日优先于周/月规则。"""
    s = day.isoformat() if isinstance(day, dt.date) else str(day)[:10]
    if s in ((cfg or {}).get("makeups") or ()):
        return True
    if s in ((cfg or {}).get("holidays") or ()):
        return False
    c = cfg or _rule_config({})
    if c["mode"] == "MONTHLY":
        return bool(c["monthly_dates"]) and day.day in c["monthly_dates"]
    return day.weekday() in c["weekly_days"]


def workday_list(start_date, count, cfg):
    """从 start_date（含）起，第 0..count-1 个出勤日的日期列表。"""
    out = []
    d = start_date
    guard = 0
    limit = max(count * 6 + 800, 4000)
    while len(out) < count and guard < limit:
        if is_workday(d, cfg):
            out.append(d)
        d += dt.timedelta(days=1)
        guard += 1
    return out


def day_index(date, base, cfg):
    """date 相对 base 是第几个出勤日（base 当日出勤记为 0）；非出勤日返回 None。"""
    if not is_workday(date, cfg):
        return None
    n = -1
    d = base
    guard = 0
    while d <= date and guard < 20000:
        if is_workday(d, cfg):
            n += 1
            if d == date:
                return n
        d += dt.timedelta(days=1)
        guard += 1
    return None


def period_workdays(period, gran, cfg):
    """期间内的出勤天数（负荷率分母用）。cfg=None 时退回自然日口径。"""
    if cfg is None:
        return {"day": lambda: 1,
                "week": lambda: 7 if "-W" in str(period) else 0,
                "month": lambda: _month_days(period)}.get(gran, lambda: 0)()
    if gran == "day":
        try:
            return 1 if is_workday(dt.date.fromisoformat(str(period)), cfg) else 0
        except (ValueError, TypeError):
            return 0
    if gran == "week":
        try:
            year, week = [int(x) for x in str(period).split("-W")[:2]]
            monday = dt.date.fromisocalendar(year, week, 1)
            return sum(1 for i in range(7) if is_workday(monday + dt.timedelta(days=i), cfg))
        except (ValueError, IndexError):
            return 0
    if gran == "month":
        try:
            year, month = [int(x) for x in str(period).split("-")[:2]]
            nd = _month_days(period)
            return sum(1 for i in range(1, nd + 1)
                       if is_workday(dt.date(year, month, i), cfg))
        except (ValueError, IndexError):
            return 0
    return 0


def _month_days(period):
    import calendar
    p = str(period or "")
    try:
        y, m = [int(x) for x in p.split("-")[:2]]
        return calendar.monthrange(y, m)[1]
    except (ValueError, IndexError, calendar.IllegalMonthError):
        return 0
