"""出勤日历：总日历 + 车间（班组）日历，支持多出勤时段与午休空档。

设计要点（2026-11-26）：
- 独立模块，配置存 config/calendar_plan.json（页面【后台配置 → 出勤日历】维护）。
- 总日历 `global`：出勤日规则（每周/每月）+ 节假日/补班 + 多出勤时段。
- 车间 `shops[]`：手工新建；通过区域(area)/工作中心(wc)关键字或精确名勾选归属；
  可 `inherit=True` 继承总日历，或设自己的出勤日规则/节假日/补班与时段。
- 时段 `slots`：[{start:"08:00", end:"12:00"}, {start:"13:00", end:"17:00"}]；
  时段之间/之外的空档即休息（如 12:00-13:00 午休），任务只落在时段内。
- 车间下班组 teams[] 可单独配班制/挂班次/时段（阶段 68）：出勤日继承车间，
  时段按负责的工作中心生效；同一工作中心多班组出勤不同时看 wc_team_primary。
- 时段优先级：工作中心特殊配置 > 班组 > 车间 > 总日历。
- APS 任务按 area_name / work_center_name 命中车间（顺序优先，先命中先用），
  未命中任何车间则用总日历。

本模块只算「日历与时段」，不做排程；排程器 engine 调用 available_windows()/
allocate_on_calendar() 把工时切进时段。所有函数对坏数据宽容，不抛异常给服务。
"""
import copy
import datetime as dt
import re

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------- 解析与规整 ----------------

def parse_time(value, default=None):
    """'08:00' / '8:00' → 分钟数(480)；'24:00' → 1440（跨天班次当天满段）；非法返回 default。"""
    m = _TIME_RE.match(str(value or "").strip())
    if not m:
        return default
    h, mi = int(m.group(1)), int(m.group(2))
    if mi > 59 or h > 24 or (h == 24 and mi != 0):
        return default
    return h * 60 + mi


def fmt_time(minutes):
    minutes = int(minutes)
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def norm_slots(value):
    """规整时段列表为 [(start_min,end_min),...]，去空段/重叠合并，按开始排序。"""
    out = []
    if not isinstance(value, (list, tuple)):
        return out
    for s in value:
        if not isinstance(s, dict):
            continue
        a = parse_time(s.get("start"))
        b = parse_time(s.get("end"))
        if a is None or b is None or b <= a:
            continue
        out.append((a, b))
    out.sort()
    merged = []
    for a, b in out:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def norm_slots_out(value):
    """输出给前端的规整时段（字符串形式）。

    同时接受原始 dict 列表与已规整的 (start_min,end_min) 元组列表。
    """
    pairs = norm_slots(value)
    if not pairs and isinstance(value, (list, tuple)):
        for s in value:
            if isinstance(s, (list, tuple)) and len(s) == 2:
                try:
                    pairs.append((int(s[0]), int(s[1])))
                except (TypeError, ValueError):
                    pass
            elif isinstance(s, dict):
                a, b = parse_time(s.get("start")), parse_time(s.get("end"))
                if a is not None and b is not None and b > a:
                    pairs.append((a, b))
    return [{"start": fmt_time(a), "end": fmt_time(b)} for a, b in pairs]


def _norm_rules(cal):
    """只规整出勤日规则（周/月），复用思路与 workcal 一致。"""
    cal = cal or {}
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
        weekly = list(range(ppw))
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


def _clean_dates(value, label="日期"):
    """日期清洗：接受 ['YYYY-MM-DD', ...]、逗号串和 'a~b' 区间（含跨月跨年）。"""
    if value in (None, "", [], (), {}):
        return []
    try:
        from app import workcal
        return workcal.parse_dates(value, label)
    except (ValueError, TypeError):
        # 有坏 token 时保住其中合法的完整日期，不让整个字段丢失
        if isinstance(value, (list, tuple, set)):
            return sorted({str(x)[:10] for x in value
                           if re.match(r"^\d{4}-\d{2}-\d{2}$", str(x or ""))})
        return []


def _default_dates_field(value, label, out):
    """兼容字符串日期输入（调用 workcal.parse_dates）。"""
    if isinstance(value, str) and value.strip():
        try:
            from app import workcal
            return workcal.parse_dates(value, label)
        except ValueError:
            return []
    return out


def norm_calendar(cfg):
    """规整一组日历为统一结构：rules + holidays/makeups + slots。"""
    cfg = cfg or {}
    rules = _norm_rules(cfg)
    holi = _clean_dates(cfg.get("holidays"))
    make = _clean_dates(cfg.get("makeups"))
    if not holi:
        holi = _default_dates_field(cfg.get("holidays"), "节假日", holi)
    if not make:
        make = _default_dates_field(cfg.get("makeups"), "补班日", make)
    rules.update({"holidays": holi, "makeups": make,
                  "slots": norm_slots(cfg.get("slots"))})
    return rules


# ---------------- 配置访问与继承 ----------------

def global_calendar(plan):
    """取总日历的规整结构。"""
    return norm_calendar((plan or {}).get("global") or {})


def shop_list(plan):
    return [s for s in ((plan or {}).get("shops") or []) if isinstance(s, dict)]


def match_shop(plan, area_name="", work_center_name=""):
    """按任务区域/工作中心命中车间；命中多个取配置顺序最靠前的。

    匹配规则（同组内为「或」）：
    - areas：区域名精确包含关键字（子串匹配，忽略大小写）；
    - work_centers：工作中心名精确包含关键字；
    - 两者都为空的车间视为「不自动匹配」，仅手动选用。
    """
    a, w = str(area_name or ""), str(work_center_name or "")
    for s in shop_list(plan):
        areas = [str(x) for x in (s.get("areas") or []) if str(x).strip()]
        wcs = [str(x) for x in (s.get("work_centers") or []) if str(x).strip()]
        if not areas and not wcs:
            continue
        if any(k and k in a for k in areas):
            return s
        if any(k and k in w for k in wcs):
            return s
    return None


# ---------------- 按月版本化：按任务日期取对应月的配置 ----------------

def month_key(day):
    """日期 → 'YYYY-MM'。"""
    if isinstance(day, dt.date):
        return day.strftime("%Y-%m")
    return str(day or "")[:7]


def available_months(plan):
    """配置里已有的月份列表（升序）。无 months 返回空（视作单套默认）。"""
    ms = (plan or {}).get("months")
    if not isinstance(ms, dict):
        return []
    return sorted(k for k in ms.keys() if re.match(r"^\d{4}-\d{2}$", str(k)))


def available_schemes(plan):
    """出勤方案名列表（固定4方案；老配置返回空）。"""
    ss = (plan or {}).get("schemes")
    if not isinstance(ss, dict) or not ss:
        return []
    names = ("方案1", "方案2", "方案3", "方案4")
    return [n for n in names if n in ss] or sorted(ss.keys())


def plan_for_scheme(plan, scheme=None):
    """取某个方案的单套配置；无 schemes 时返回 plan 自身（兼容老单套/月度）。"""
    p = plan or {}
    ss = p.get("schemes")
    if not isinstance(ss, dict) or not ss:
        return p
    name = str(scheme or "")
    if name in ss and isinstance(ss[name], dict):
        return ss[name]
    active = str(p.get("active_scheme") or "")
    if active in ss and isinstance(ss[active], dict):
        return ss[active]
    return ss[sorted(ss.keys())[0]]


def plan_for_date(plan, day, scheme=None):
    """按「方案 + 任务日期」取最终单月配置。

    优先级：schemes（方案版，新）> months（月度版，废弃兼容）> 老单套。
    scheme 参数指定用哪套方案出勤；不传用 active_scheme。
    返回单月配置对象 {global, shifts, shops, work_center_cal}，已应用日期段覆盖。
    """
    plan = plan or {}
    if scheme is not None or (isinstance(plan.get("schemes"), dict) and plan["schemes"]):
        base = plan_for_scheme(plan, scheme)
        return apply_shift_periods(plan, day, base)
    ms = plan.get("months")
    if not isinstance(ms, dict) or not ms:
        return apply_shift_periods(plan, day, plan)   # 向后兼容：老配置顶层即单月
    key = month_key(day)
    if key in ms and isinstance(ms[key], dict):
        return apply_shift_periods(plan, day, ms[key])
    active = str(plan.get("active_month") or "")
    if active in ms and isinstance(ms[active], dict):
        chosen = ms[active]
    else:
        keys = available_months(plan)
        chosen = ms[keys[0]] if keys else plan
    return apply_shift_periods(plan, day, chosen)


# ---------------- 班制时间段（阶段 71：月内/跨月切单双班） ----------------

def parse_shift_periods(value):
    """规整班制时间段 [{from,to,shift_mode,shifts,workdays}]；坏数据直接跳过。

    workdays（阶段 83：方案内精确出勤日）：0~6 表示周一~周日，为空/None 表示不覆盖，
    跟随方案总日历。精确指定如 [0,1,2,3,4] = 双休，[0,1,2,3,4,5] = 单休。
    """
    out = []
    if not isinstance(value, (list, tuple)):
        return out
    for p in value:
        if not isinstance(p, dict):
            continue
        a, b = str(p.get("from") or "")[:10], str(p.get("to") or "")[:10]
        if not _DATE_RE.match(a) or not _DATE_RE.match(b) or b < a:
            continue
        mode = str(p.get("shift_mode") or "").upper()
        if mode not in ("INHERIT", "SINGLE", "DOUBLE"):
            continue
        shifts = [str(x) for x in (p.get("shifts") or []) if str(x).strip()]
        wd = p.get("workdays")
        workdays = None
        if isinstance(wd, list) and wd:
            try:
                workdays = sorted({max(0, min(6, int(x))) for x in wd})
            except (TypeError, ValueError):
                workdays = None
        out.append({"from": a, "to": b, "shift_mode": mode, "shifts": shifts,
                    "workdays": workdays})
    return out


def apply_shift_periods(plan, day, monthly_plan):
    """按任务日期应用车间/班组的班制时间段覆盖，返回新的单月配置副本。

    - 时间段可跨月：扫描全部月份配置 + 顶层单套配置，命中当天的段都生效；
      同一对象多条重叠时「任务日期所在月的配置」优先，其余按月份升序。
    - 只覆盖 shift_mode / shifts（时段由班次自动算出），出勤日规则不动。
    - 深拷贝保护原配置，engine 的按日缓存不会互相污染。
    """
    if day is None or not isinstance(monthly_plan, dict):
        return monthly_plan
    ds = day.isoformat() if isinstance(day, dt.date) else str(day)[:10]
    if not _DATE_RE.match(ds):
        return monthly_plan
    sources = []
    # monthly_plan 是当前实际生效的方案/月份配置，必须优先收集（方案版下 shops 在它里面）
    if isinstance(monthly_plan, dict) and monthly_plan is not plan:
        sources.append(monthly_plan)
    if isinstance(plan, dict):
        ms = plan.get("months")
        if isinstance(ms, dict):
            key = month_key(day)
            if key in ms and isinstance(ms[key], dict):
                sources.append(ms[key])
            for k in available_months(plan):
                if k != key and isinstance(ms[k], dict):
                    sources.append(ms[k])
        sources.append(plan)
    hits = {}   # (车间名, 班组名或'') -> [period]
    global_wd = None  # 阶段83：方案内日期段精确出勤日（全厂级覆盖）
    for src in sources:
        for s in shop_list(src):
            sname = str(s.get("name") or "")
            for p in parse_shift_periods(s.get("shift_periods")):
                if p["from"] <= ds <= p["to"]:
                    hits.setdefault((sname, ""), []).append(p)
                    if global_wd is None and p.get("workdays"):
                        global_wd = p["workdays"]
            for t in teams_of(s):
                key = (sname, str(t.get("name") or ""))
                for p in parse_shift_periods(t.get("shift_periods")):
                    if p["from"] <= ds <= p["to"]:
                        hits.setdefault(key, []).append(p)
                        if global_wd is None and p.get("workdays"):
                            global_wd = p["workdays"]
    if not hits and global_wd is None:
        return monthly_plan
    out = copy.deepcopy(monthly_plan)
    # 出勤日覆盖：命中日期段的 workdays 精确指定本周哪几天出勤（0=周一…6=周日）
    if global_wd is not None:
        g = out.setdefault("global", {})
        g["mode"] = "WEEKLY"
        g["weekly_days"] = list(global_wd)
        g["workdays_per_week"] = len(global_wd)
    for s in shop_list(out):
        sname = str(s.get("name") or "")
        ps = hits.get((sname, "")) or []
        if ps:
            mode = ps[0]["shift_mode"]
            s["shift_mode"] = mode
            s["shifts"] = list(ps[0]["shifts"]) if mode != "INHERIT" else []
        for t in teams_of(s):
            ps = hits.get((sname, str(t.get("name") or ""))) or []
            if ps:
                mode = ps[0]["shift_mode"]
                t["shift_mode"] = mode
                t["shifts"] = list(ps[0]["shifts"]) if mode != "INHERIT" else []
    return out


def _resolve_one(plan, node, fallback_name=""):
    """解析一个基础节点（总日历/车间自身 calendar）的日历，不含班次/继承递归。"""
    g = global_calendar(plan)
    inherit = bool(node.get("inherit", True))
    own = norm_calendar(node.get("calendar") or {})
    if inherit:
        out = dict(g)
        out["holidays"] = sorted(set(g["holidays"]) | set(own["holidays"]))
        out["makeups"] = sorted(set(g["makeups"]) | set(own["makeups"]))
        if own["slots"]:
            out["slots"] = own["slots"]
            src = "自身时段"
        else:
            src = "总日历"
    else:
        out = dict(own)
        src = "独立日历"
    out.update({"inherit": inherit, "shop_name": str(node.get("name") or fallback_name),
                "slot_source": src})
    return out


def teams_of(shop):
    """车间下班组列表（只取 dict、有名称）。班组也可单独配出勤时段（阶段 68）。"""
    if not shop:
        return []
    return [t for t in (shop.get("teams") or [])
            if isinstance(t, dict) and str(t.get("name") or "").strip()]


def team_for_wc(plan, shop, wc_name):
    """工作中心 → 负责班组。

    - 取该车间下 work_centers 包含此工作中心的班组；
    - 多个候选且出勤不同时，按单月配置的 wc_team_primary{工作中心:班组名} 选主；
    - 未指定主班组则取配置顺序最靠前的（与车间匹配规则一致）。
    """
    wc = str(wc_name or "")
    if not wc or not shop:
        return None
    cands = [t for t in teams_of(shop)
             if wc in [str(x) for x in (t.get("work_centers") or [])]]
    if not cands:
        return None
    primary_map = (plan or {}).get("wc_team_primary")
    primary = str(primary_map.get(wc) or "") if isinstance(primary_map, dict) else ""
    if primary:
        for t in cands:
            if str(t.get("name") or "") == primary:
                return t
    return cands[0]


def team_calendar(plan, shop, team, wc_name=""):
    """班组日历：出勤日规则/节假日/补班继承车间（再往上是总日历），只覆盖出勤时段。

    优先级（阶段 68）：班组挂班次 → 班组直接配时段 → 车间日历。
    班组字段：{name, work_centers, shift_mode:INHERIT|SINGLE|DOUBLE,
               shifts:[班次名], calendar:{inherit:bool, slots:[...]}}
    """
    base = shop_calendar(plan, shop)
    if not team:
        return base
    name = str(team.get("name") or "班组")
    base_shop = str(base.get("shop_name") or "")
    by_name = {str(s.get("name")): s for s in ((plan or {}).get("shifts") or [])
               if isinstance(s, dict)}
    mode = str(team.get("shift_mode") or "INHERIT").upper()
    chosen = ([str(x) for x in (team.get("shifts") or []) if str(x) in by_name]
              if mode in ("SINGLE", "DOUBLE") else [])
    if chosen:
        pairs = []
        for sn in chosen:
            pairs.extend(shift_slots(by_name[sn]))
        # 跨天夜班（分钟>1440）按自然日拆段，避免 fmt_time 产出 24:xx 被丢弃
        local = shift_slots_out(pairs)
        slots = norm_slots([{"start": s["start"], "end": s["end"]} for s in local])
        return _with_slots(base, slots, "班组[%s]挂班次(%s)" % (name, "+".join(chosen)), base_shop)
    cal = team.get("calendar")
    if isinstance(cal, dict) and not bool(cal.get("inherit", True)):
        own = norm_calendar(cal)
        if own["slots"]:
            return _with_slots(base, own["slots"], "班组[%s]单独配时段" % name, base_shop)
    return base


def shift_slots(shift):
    """班次 → 出勤时段（分钟对）：上班 − 下班 − 所有休息段。
    shift = {name, on, off, breaks:[{start,end}]}；跨天用 slots_from_shift 处理。
    """
    if not isinstance(shift, dict):
        return []
    breaks = shift.get("breaks") or []
    return slots_from_shift(shift.get("on"), shift.get("off"), breaks)


def _with_slots(base, slots, label, shop_name=""):
    """用一组分钟对时段覆盖基础日历的时段；出勤日规则/节假日/补班来自 base。

    base 为车间自身解析后的日历（独立配置时是车间规则，继承时是总日历规则），
    不能固定用总日历，否则「车间出勤日单独配置」在挂班次后会被静默丢弃。
    """
    out = dict(base or global_calendar({}))
    out.update({"slots": slots, "slot_source": label, "shop_name": shop_name})
    return out


def shop_calendar(plan, shop):
    """车间日历：挂班次 → 各班次出勤时段并集；没挂班次用车间自身 calendar；都没有用总日历。
    这是工作中心继承的"车间出勤"层。
    """
    g = global_calendar(plan)
    if not shop:
        out = dict(g)
        out.update({"inherit": False, "shop_name": "", "slot_source": "总日历"})
        return out
    name = str(shop.get("name") or "")
    shifts_by_name = {str(s.get("name")): s for s in (plan.get("shifts") or [])
                      if isinstance(s, dict)}
    chosen = [str(x) for x in (shop.get("shifts") or []) if str(x) in shifts_by_name]
    if chosen:
        pairs = []
        for sn in chosen:
            pairs.extend(shift_slots(shifts_by_name[sn]))
        # 跨日段（分钟>1440，如夜班次日 00:40-06:00）先按自然日拆成本地时间，
        # 否则 fmt_time 会产出 "24:40" 被 parse_time 判非法丢弃。
        local = shift_slots_out(pairs)
        slots = norm_slots([{"start": s["start"], "end": s["end"]} for s in local])
        label = "车间[%s]挂班次(%s)" % (name, "+".join(chosen))
        return _with_slots(_resolve_one(plan, shop, name), slots, label, name)
    # 没挂班次 → 用车间自身 calendar（老配置兼容）
    return _resolve_one(plan, shop, name)


def wc_calendar(plan, wc_name, shop=None, team=None):
    """工作中心日历（四级继承）：
    - work_center_cal 有单独配置且 inherit=false → 用它（特殊工位，最高优先）；
    - 否则用负责该工作中心的班组出勤（team_calendar，只覆盖时段）；
    - 班组没单独配 → 继承车间出勤（shop_calendar）；
    - 没有车间 → 总日历。
    team 可显式传入；不传时按 plan.wc_team_primary / 顺序自动挑班组。
    """
    wc_name = str(wc_name or "")
    cfg = ((plan or {}).get("work_center_cal") or {}).get(wc_name)
    if isinstance(cfg, dict) and not cfg.get("inherit", True):
        own = norm_calendar(cfg.get("calendar") or {})
        if own["slots"]:
            out = _with_slots(shop_calendar(plan, shop), own["slots"],
                              "工作中心[%s]单独配置" % wc_name, wc_name)
            return out
    if team is None:
        team = team_for_wc(plan, shop, wc_name)
    if team:
        return team_calendar(plan, shop, team, wc_name)
    return shop_calendar(plan, shop)


def resolve_calendar(plan, shop=None):
    """车间最终日历（供车间级匹配/预览用）：等价于 shop_calendar。
    实际排程请用 wc_calendar(plan, 工作中心名, shop) 拿到工位级时段。
    """
    return shop_calendar(plan, shop)


# ---------------- 日期与时段 ----------------

def is_workday(day, cal):
    s = day.isoformat() if isinstance(day, dt.date) else str(day)[:10]
    if s in (cal.get("makeups") or ()):
        return True
    if s in (cal.get("holidays") or ()):
        return False
    if cal.get("mode") == "MONTHLY":
        return bool(cal.get("monthly_dates")) and day.day in cal["monthly_dates"]
    return day.weekday() in (cal.get("weekly_days") or [])


def next_workday(start, cal):
    d = start
    for _ in range(3660):
        if is_workday(d, cal):
            return d
        d += dt.timedelta(days=1)
    return start


def available_windows(day, cal):
    """某出勤日的可用时段列表 [(datetime start, datetime end)]；非出勤日空。"""
    if not is_workday(day, cal):
        return []
    base = dt.datetime.combine(day, dt.time(0, 0))
    return [(base + dt.timedelta(minutes=a), base + dt.timedelta(minutes=b))
            for a, b in (cal.get("slots") or [])]


def day_capacity_hours(cal):
    """一个出勤日的可用小时数（时段总和）。"""
    return sum((b - a) / 60.0 for a, b in (cal.get("slots") or []))


def allocate(resource, earliest, hours, busy, cal, blocked=None):
    """把 hours 工时切进出勤时段，返回 (start, end)；跨天/跨休息自动连续排。

    - busy: {resource: [(start,end),...]} 已占用区间（会被原地追加）；
    - cal: resolve_calendar() 结果；
    - blocked: 可选回调 blocked(day)->bool，命中则该日禁排（阶段 72 异常日历用）；
    - 只在出勤日的时段内分配，跳过午休/节假日/非出勤时段；
    - 兼容 hours<=0：返回 (earliest, earliest)。
    """
    if hours is None or hours <= 0.000001:
        return earliest, earliest
    t = earliest
    remain = float(hours)
    first_start = last_end = None
    guard = 0
    while remain > 0.00001:
        guard += 1
        if guard > 20000:
            raise RuntimeError("出勤日历排程超过 20000 次循环，请检查时段与负荷配置")
        d = t.date()
        _skip = not is_workday(d, cal) or bool(blocked and blocked(d))
        if _skip:
            # 一天一天推进直到「出勤且未被异常禁排」，避免 blocked 日被重复选中
            d += dt.timedelta(days=1)
            for _ in range(3660):
                if is_workday(d, cal) and not (blocked and blocked(d)):
                    break
                d += dt.timedelta(days=1)
            t = dt.datetime.combine(d, dt.time(0, 0))
            continue
        windows = available_windows(d, cal)
        if not windows:
            d = next_workday(d + dt.timedelta(days=1), cal)
            t = dt.datetime.combine(d, dt.time(0, 0))
            continue
        for ws, we in windows:
            # 把已占用区间按当前时段裁剪，找空档
            cuts = sorted((max(ws, s), min(we, e)) for s, e in busy.get(resource, [])
                          if e > ws and s < we)
            cursor = max(ws, t)

            def _fill_until(limit):
                """在 [cursor, limit) 里尽量放入 remain，推进 cursor/last_end。"""
                nonlocal cursor, remain, first_start, last_end
                if limit <= cursor or remain <= 0.00001:
                    return
                use_min = min(remain * 60.0, (limit - cursor).total_seconds() / 60.0)
                if use_min <= 0.000001:
                    return
                st, en = cursor, cursor + dt.timedelta(minutes=use_min)
                if first_start is None:
                    first_start = st
                busy.setdefault(resource, []).append((st, en))
                remain -= use_min / 60.0
                last_end = en
                cursor = en

            for s, e in cuts:
                if e <= cursor:
                    continue
                if s > we:
                    break
                _fill_until(min(s, we))
                cursor = max(cursor, e)
                if remain <= 0.00001:
                    break
            if remain <= 0.00001:
                break
            _fill_until(we)
        if remain <= 0.00001:
            break
        # 当天时段用完，跳到下一个「出勤且未被异常禁排」日 00:00
        nd = next_workday(d + dt.timedelta(days=1), cal)
        for _ in range(3660):
            if not (blocked and blocked(nd)):
                break
            nd = next_workday(nd + dt.timedelta(days=1), cal)
        t = dt.datetime.combine(nd, dt.time(0, 0))
    return first_start, last_end


def slots_from_shift(to_work, off_work, breaks):
    """把考勤库的「班次上下班时间 + 休息段」转换为出勤时段列表。

    to_work/off_work 为 'HH:MM'，breaks 为 [{'start','end','name'},...]。
    返回 [(start_min,end_min),...]：工作窗口减去所有休息段。
    跨天班次（off < start）按次日处理，分钟数可超过 1440；
    休息段若落在工作窗口内（含跨天偏移 1440）即扣除。

    例：08:00-17:30 减 12:00-13:30 → [(480,720),(810,1050)]
    """
    a = parse_time(to_work)
    b = parse_time(off_work)
    if a is None or b is None:
        return []
    if b <= a:
        b += 1440  # 跨天（夜班）
    spans = [(a, b)]
    for br in breaks or []:
        # 兼容两种字段名：出勤日历 slots 用 start/end，考勤库 att_break_time 用 start_time/end_time
        s = parse_time((br.get("start") or br.get("start_time")) if isinstance(br, dict) else None)
        e = parse_time((br.get("end") or br.get("end_time")) if isinstance(br, dict) else None)
        if s is None or e is None:
            continue
        if e <= s:
            e += 1440  # 休息段自身跨零点，如 23:40-00:40
        # 休息段可能在当天或次日（跨天班次）：只取第一个能落入工作窗口的偏移，
        # 不要对 0 和 1440 都扣 —— 跨天夜班会把同一段扣两次产生错误段。
        chosen = None
        for shift in (0, 1440):
            bs, be = s + shift, e + shift
            if bs >= a and be <= b:  # 完整落在工作窗口内
                chosen = (bs, be)
                break
        if chosen is None:
            # 休息段部分越界（如跨零点但窗口也跨零点）：取与窗口有交集的那次偏移
            for shift in (0, 1440):
                bs, be = s + shift, e + shift
                if be > a and bs < b:
                    chosen = (max(bs, a), min(be, b))
                    break
        if chosen is None:
            continue
        bs, be = chosen
        new = []
        for ws, we in spans:
            if be <= ws or bs >= we:
                new.append((ws, we))
                continue
            if ws < bs:
                new.append((ws, bs))
            if be < we:
                new.append((be, we))
        spans = new
    return [(s, e) for s, e in spans if e - s > 0]


def shift_slots_out(pairs):
    """段列表转前端字符串形式。跨天段（分钟 >1440）按自然日拆开：
    当天部分截止 24:00，次日部分从 00:00 起。完全落在次日的段正确保留其起止。
    """
    out = []
    for a, b in pairs:
        if a < 1440:
            out.append({"start": fmt_time(a),
                        "end": "24:00" if b > 1440 else fmt_time(b)})
        if b > 1440:
            out.append({"start": fmt_time(max(a, 1440) - 1440), "end": fmt_time(b - 1440)})
    return out


def preview_day(day, cal):
    """给前端的某日预览：出勤? 时段列表 + 休息空档 + 可用小时。"""
    work = is_workday(day, cal)
    wins = available_windows(day, cal) if work else []
    slots = [[ws.strftime("%H:%M"), we.strftime("%H:%M")] for ws, we in wins]
    gaps = []
    if wins:
        for i in range(len(wins) - 1):
            gaps.append([wins[i][1].strftime("%H:%M"), wins[i + 1][0].strftime("%H:%M")])
    return {"date": day.isoformat(), "workday": work, "slots": slots,
            "gaps": gaps, "capacity_hours": round(sum(
                (we - ws).total_seconds() / 3600.0 for ws, we in wins), 4),
            "calendar": cal.get("shop_name") or "总日历",
            "slot_source": cal.get("slot_source", "")}
