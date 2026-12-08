"""负荷分析 + 缺件提醒（阶段 48）。

只读自有 SQLite 中的计算结果（APS 任务 / MRP 明细 / 包装任务）与 MES 快照，
不重算 MRP/APS，也不写回 MES。所有汇总口径由调用方参数决定。
"""
import calendar
import datetime as dt
import math
from collections import defaultdict

from app import config, store, workcal

# 结果来源 -> 中文名、日期基准、负荷指标名
SOURCE_META = {
    "APS": {"label": "APS 排程计划", "date_basis": "计划开工日", "load": "负荷工时(小时)",
            "qty": "排产数量", "extra": "超期任务"},
    "MRP": {"label": "MRP 需求计划", "date_basis": "需求交期", "load": "净需求(件)",
            "qty": "毛需求(件)", "extra": "缺口行数"},
    "PACK": {"label": "包装计划", "date_basis": "计划开工日（无排程时取交期）", "load": "包装工时(小时)",
             "qty": "待包装数量", "extra": "超期 / 超配员 / 缺工时"},
}

# 每种来源可选的分组维度：key -> (中文名, 取值方式)
GROUP_META = {
    "APS": {
        "process": ("工艺分类", "process"),
        "work_center": ("工作中心", "work_center_name"),
        "equip": ("设备", "equip_code"),
        "work_cell": ("工位", "work_cell"),
    },
    "MRP": {
        "plan": ("计划分类", "plan"),
        "item_type": ("物料类型", "item_type"),
        "level": ("BOM 层级", "level"),
    },
    "PACK": {
        "pack_mode": ("包装方式", "pack_mode"),
        "pack_type": ("包装大类", "pack_type"),
        "cus_name": ("客户", "cus_name"),
        "sxd_name": ("仕向地", "sxd_name"),
    },
}

GRAN_META = {"day": "日", "week": "周", "month": "月"}


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _iso_week(day):
    try:
        y, w, _ = dt.date.fromisoformat(str(day)[:10]).isocalendar()
        return "%04d-W%02d" % (y, w)
    except (ValueError, TypeError):
        return ""


def _week_label(iso):
    try:
        y, w = str(iso).split("-W")
        mon = dt.date.fromisocalendar(int(y), int(w), 1)
        sun = mon + dt.timedelta(days=6)
        return "%02d/%02d-%02d/%02d" % (mon.month, mon.day, sun.month, sun.day)
    except (ValueError, TypeError):
        return ""


def _period(day, gran):
    d = str(day or "")[:10]
    if not d:
        return "未排日期"
    if gran == "week":
        return _iso_week(d) or "未排日期"
    if gran == "month":
        return d[:7]
    return d


def period_label(period, gran):
    return _week_label(period) if gran == "week" else str(period)


def _period_days(period, gran):
    """期间包含的自然日数：排程模型不排除周末，周=7 天，月=当月天数。"""
    p = str(period or "")
    if gran == "day":
        return 1
    if gran == "week":
        return 7 if "-W" in p else 0
    if gran == "month":
        try:
            y, m = [int(x) for x in p.split("-")[:2]]
            return calendar.monthrange(y, m)[1]
        except (ValueError, IndexError, calendar.IllegalMonthError):
            return 0
    return 0


def _event_dt(value, is_end=False):
    try:
        d = dt.datetime.strptime(str(value)[:16], "%Y-%m-%d %H:%M")
        return d + dt.timedelta(minutes=1) if is_end else d
    except (ValueError, TypeError):
        return None


def _period_bounds(period, gran):
    """期间的 [起, 止) 时间窗，用于把跨天任务的人·时按实际占用日期切分。"""
    p = str(period or "")
    try:
        if gran == "day":
            lo = dt.datetime.fromisoformat(p[:10])
            return lo, lo + dt.timedelta(days=1)
        if gran == "week":
            y, w = [int(x) for x in p.split("-W")[:2]]
            lo = dt.datetime.combine(dt.date.fromisocalendar(y, w, 1), dt.time(0, 0))
            return lo, lo + dt.timedelta(days=7)
        if gran == "month":
            y, m = [int(x) for x in p.split("-")[:2]]
            lo = dt.datetime(y, m, 1)
            hi = dt.datetime(y + (m == 12), (m % 12) + 1, 1)
            return lo, hi
    except (ValueError, IndexError):
        pass
    return None, None


def _sweep(intervals, lo, hi):
    """扫描线统计 [lo,hi) 内的同时在岗峰值与人·时（跨天任务按实际重叠切分）。"""
    ev = []
    for s, e, people in intervals:
        ev.append((s, 1, people))
        ev.append((e, 0, -people))
    ev.sort(key=lambda x: (x[0], x[1]))
    cur = peak = area = 0.0
    prev = None
    for t, _typ, delta in ev:
        if prev is not None and t > lo and prev < hi and cur > 0:
            a, b = max(prev, lo), min(t, hi)
            if b > a:
                area += cur * (b - a).total_seconds() / 3600
                peak = max(peak, cur)
        if t >= hi:
            break
        cur += delta
        prev = t
    return int(peak), area


def _pack_day_usage(rows, cfg):
    """按排产器的工作分钟槽还原包装组逐日占用：{方式: {'peak':{日:人}, 'minutes':{日:人·分}}}。

    排产器用「第 idx 个上岗分钟」而不是自然小时计时，跨天任务中间的非出勤时段不算占用；
    直接用 plan_start/plan_end 的自然时间差会把夜里的非工作时间也算进去。
    """
    cap_map = _pack_capacity_map(cfg)
    top = {}
    for c in cap_map.values():
        top = c
        break
    groups = {str(r.get("pack_mode") or "") for r in rows if r.get("pack_mode")}
    out = {}
    for mode in groups:
        c = cap_map.get(mode) or top
        if not c:
            continue
        wpd = max(1, int(round(_f(c.get("shift_hours") or 8, 8) * 60 *
                               (2 if c.get("shift_mode") == "DOUBLE" else 1))))
        try:
            sh, sm = [int(x) for x in str(c.get("start_time") or "08:00").split(":")[:2]]
        except (ValueError, IndexError):
            sh, sm = 8, 0
        start_min = sh * 60 + sm
        grows = [r for r in rows if str(r.get("pack_mode") or "") == mode
                 and r.get("plan_start") and r.get("plan_end")]
        if not grows:
            continue
        base = min(dt.date.fromisoformat(str(r["plan_start"])[:10]) for r in grows)
        cal = c.get("calendar") or workcal.cal_config(c)
        # 阶段53：把「第几个出勤日」映射到真实日期；休息日不出现在列表里，
        # 与 packaging.py 的 workday_list 同源，避免跨周末时槽位错位。
        max_slot_day = max((dt.date.fromisoformat(str(r["plan_end"])[:10]) - base).days + 2
                           for r in grows)
        workdays = workcal.workday_list(base, max(60, max_slot_day + 2), cal)
        occ = defaultdict(int)

        def idx_of(ts):
            d = dt.datetime.strptime(str(ts)[:16], "%Y-%m-%d %H:%M")
            wi = workcal.day_index(d.date(), base, cal)
            if wi is None:
                return None
            return wi * wpd + (d.hour * 60 + d.minute - start_min)

        for r in grows:
            people = int(_f(r.get("need_people")))
            if people <= 0:
                continue
            a, b = idx_of(r["plan_start"]), idx_of(r["plan_end"])
            if a is None or b is None:
                continue
            if b < a:
                a, b = b, a
            for i in range(a, b + 1):
                wd = workdays[i // wpd] if i // wpd < len(workdays) else base + dt.timedelta(days=i // wpd)
                occ[(wd, i % wpd)] += people
        peak, minutes = defaultdict(int), defaultdict(int)
        for (day, _off), people in occ.items():
            minutes[day] += people
            peak[day] = max(peak[day], people)
        out[mode] = {"peak": peak, "minutes": minutes}
    return out


def _pack_capacity_map(cfg):
    """每种包装方式的每日可用工时（人·时）= 出勤小时 × 班次 × 标准配员。

    与 packaging.py 的分组来源保持一致：worktime.fallback_by_bzfs 的方式名 +
    capacity.by_mode 手工新增组；未单独配置的组继承顶层参数。
    """
    pk = next((r for r in (cfg or {}).get("rules") or []
               if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    cap = params.get("capacity") or {}
    wt = params.get("worktime") or {}
    top = {"shift_hours": _f(cap.get("shift_hours") or 8, 8),
           "shift_mode": str(cap.get("shift_mode") or "SINGLE").upper(),
           "std_manning": int(_f(cap.get("std_manning") or 1, 1)),
           "enabled": bool(cap.get("enabled", True))}
    names = []
    for v in (wt.get("fallback_by_bzfs") or {}).values():
        s = str(v or "").strip()
        if s and s not in names:
            names.append(s)
    for k in (cap.get("by_mode") or {}):
        if k not in names:
            names.append(k)
    out = {}
    for name in names:
        c = dict(top)
        c.update((cap.get("by_mode") or {}).get(name) or {})
        c["shift_mode"] = str(c.get("shift_mode") or "SINGLE").upper()
        c["enabled"] = bool(c.get("enabled", True))
        # 阶段54：班组日历 = 总日历 + 该组差异（节假日/补班按优先级合并）
        c["calendar"] = workcal.resolve_config(cap, name)
        if not c["enabled"]:
            c["hours_per_day"] = 0.0
        else:
            c["hours_per_day"] = round(
                _f(c.get("shift_hours") or 8, 8) * (2 if c["shift_mode"] == "DOUBLE" else 1)
                * int(_f(c.get("std_manning") or 1, 1)), 4)
        out[name] = c
    return out


def _plan_case():
    """与 api._plan_case 相同的分类规则（config/plan_categories.json，首命中）。"""
    cfg = config.load_plan_categories()
    whens, args = [], []
    for r in cfg["rules"]:
        conds = []
        for p in (r.get("code_prefixes") or []):
            conds.append("SUBSTR(IFNULL(d.inv_code,''),1,?)=?")
            args.extend([len(p), p])
        for t in (r.get("item_types") or []):
            conds.append("d.item_type = ?")
            args.append(t)
        for k in (r.get("area_keywords") or []):
            conds.append("IFNULL(l.name,'') LIKE ?")
            args.append("%" + k + "%")
        for w in (r.get("work_center_keywords") or []):
            conds.append("IFNULL(wc.name,'') LIKE ?")
            args.append("%" + w + "%")
        if r.get("no_route"):
            conds.append("(d.route_gid IS NULL OR d.route_gid='')")
        if conds:
            whens.append("WHEN (" + " OR ".join(conds) + ") THEN ?")
            args.append(r["key"])
    expr = ("CASE " + " ".join(whens) + " ELSE ? END") if whens else "?"
    args.append(cfg.get("fallback_key", "ALL"))
    return expr, args, cfg


def latest_run(con, source):
    """返回该来源最近一次计算批次 {"run_id","created_at",...}，没有则 None。"""
    if source == "APS":
        r = con.execute("SELECT run_id,created_at,task_count FROM aps_run ORDER BY created_at DESC LIMIT 1").fetchone()
    elif source == "PACK":
        r = con.execute("SELECT run_id,created_at,task_count FROM pack_run ORDER BY created_at DESC LIMIT 1").fetchone()
    else:
        r = con.execute("SELECT run_id,created_at,detail_count FROM mrp_run ORDER BY created_at DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def available_runs(con):
    out = []
    for key in ("AUTO", "APS", "MRP", "PACK"):
        if key == "AUTO":
            out.append({"key": key, "label": "自动（优先 APS，其次 MRP / 包装）", "run_id": "", "created_at": ""})
            continue
        r = latest_run(con, key)
        out.append({"key": key, "label": SOURCE_META[key]["label"],
                    "run_id": (r or {}).get("run_id", ""), "created_at": (r or {}).get("created_at", "")})
    return out


def _choose_run(con, source, run_id):
    """AUTO：按 APS → MRP → PACK 顺序挑最近算好的计划；指定 run_id 时以 run_id 前缀判定来源。"""
    if run_id:
        prefix = str(run_id)[:3].upper()
        src = prefix if prefix in SOURCE_META else source
        if src in ("APS", "MRP", "PACK"):
            return src, {"run_id": run_id, "created_at": ""}
    if source in SOURCE_META:
        r = latest_run(con, source)
        return source, r
    for key in ("APS", "MRP", "PACK"):
        r = latest_run(con, key)
        if r:
            return key, r
    return "", None


def load_summary(con, source="AUTO", granularity="day", group_by="", run_id=""):
    """依据已算计划生成汇总负荷表。

    source: AUTO/APS/MRP/PACK；granularity: day/week/month；group_by: 见 GROUP_META。
    返回 {rows, periods, groups, summary, ...}，前端直接渲染透视式汇总表。
    """
    gran = granularity if granularity in GRAN_META else "day"
    src, run = _choose_run(con, source, run_id)
    if not src:
        return {"source": "", "run_id": "", "error": "还没有可依据的计算结果，请先生成 MRP / APS / 包装计划。",
                "rows": [], "periods": [], "groups": []}
    if not run or not run.get("run_id"):
        return {"source": src, "run_id": "", "error": "该来源还没有计算批次，请先生成计划。",
                "rows": [], "periods": [], "groups": []}
    rid = run["run_id"]
    fields = GROUP_META[src]
    gkey = group_by if group_by in fields else next(iter(fields))
    group_label = fields[gkey][0]
    cfg = config.load_process_types() if src in ("APS", "PACK") else None

    # 明细统一成 {period, group, day, qty, load, people, task, late, over, missing}
    items = []
    pack_usage = {}
    if src == "PACK":
        rows = store.rows(con, "SELECT * FROM pack_task WHERE run_id=?", (rid,))
        pack_usage = _pack_day_usage(rows, cfg)
        for r in rows:
            day = str(r.get("plan_start") or r.get("due_date") or "")[:10]
            g = str(r.get(fields[gkey][1]) or "未填")
            if gkey == "pack_mode" and not r.get("pack_mode"):
                # 线边出货 / 未匹配货流不进包装班组，用大类名称展示，避免混入「未填」
                g = str(r.get("pack_type") or "未分组")
            items.append({
                "period": _period(day, gran), "day": day, "group": g,
                "qty": _f(r.get("pack_qty")), "load": _f(r.get("hours")),
                "ph": _f(r.get("hours")) * int(_f(r.get("need_people"))),
                "people": int(_f(r.get("need_people"))), "task": 1,
                "start": str(r.get("plan_start") or "")[:16],
                "end": str(r.get("plan_end") or "")[:16],
                "late": 1 if int(_f(r.get("late"))) == 1 else 0,
                "over": 1 if int(_f(r.get("over_cap"))) == 1 else 0,
                "missing": 1 if "未匹配包装工时" in str(r.get("spec_source") or "") else 0,
            })
    elif src == "APS":
        rows = store.rows(con, "SELECT * FROM aps_task WHERE run_id=?", (rid,))
        for r in rows:
            day = str(r.get("plan_start") or "")[:10]
            if gkey == "process":
                p = config.classify_process(cfg, r.get("area_name"), r.get("work_center_name"), r.get("op_name"))
                g = p["label"]
            else:
                g = str(r.get(fields[gkey][1]) or "未分配")
            end = str(r.get("plan_end") or "")[:10]
            due = str(r.get("due_date") or "")[:10]
            items.append({
                "period": _period(day, gran), "day": day, "group": g,
                "qty": _f(r.get("qty")), "load": _f(r.get("load_hours")),
                "ph": 0.0,
                "people": int(_f(r.get("manning"))), "task": 1,
                "start": str(r.get("plan_start") or "")[:16],
                "end": str(r.get("plan_end") or "")[:16],
                "late": 1 if (due and end and end > due) else 0,
                "over": 0, "missing": 0,
            })
    else:
        expr, args, ccfg = _plan_case()
        extra = ""
        extra_args = []
        if gkey == "plan":
            gsql = expr
            extra = (" LEFT JOIN route_line rl ON d.route_gid=rl.gid "
                     "LEFT JOIN work_center wc ON rl.wc_gid=wc.gid "
                     "LEFT JOIN location l ON wc.location_gid=l.gid ")
            extra_args = list(args)
        elif gkey == "level":
            gsql = "CAST(d.level AS TEXT)"
        else:
            gsql = "IFNULL(d.item_type,'未分类')"
        rows = store.rows(
            con,
            "SELECT d.*, " + gsql + " AS grp FROM mrp_detail d " + extra + " WHERE d.run_id=?",
            tuple(extra_args + [rid]),
        )
        labels = {r["key"]: r["label"] for r in ccfg["rules"]}
        for r in rows:
            day = str(r.get("due_date") or "")[:10]
            g = str(r.get("grp") or "未分类")
            if gkey == "plan" and g == ccfg.get("fallback_key", "ALL"):
                g = ccfg.get("all_label", "拆分列表")
            elif gkey == "plan":
                g = labels.get(g, g)
            elif gkey == "level":
                g = "L" + g
            net = _f(r.get("net_qty"))
            items.append({
                "period": _period(day, gran), "day": day, "group": g,
                "qty": _f(r.get("gross_qty")), "load": net,
                "ph": 0.0,
                "people": 0, "task": 1, "late": 0,
                "start": "", "end": "",
                "over": 0, "missing": 1 if net > 0.0001 else 0,
            })

    # 聚合：数量/负荷/任务数求和；人数按「同一分组同一期间内，同时在岗人数峰值」计算。
    # 旧口径把单日各任务人数累加，海外组会出现 899 而配员只有 30；新口径用排程区间扫描线。
    # 人·时按区间在期间内的实际重叠时长积分，避免跨天任务整单算在开工日导致负荷率 >100%。
    agg = {}
    group_intervals = defaultdict(list)
    for x in items:
        k = (x["period"], x["group"])
        a = agg.setdefault(k, {"period": x["period"], "group": x["group"], "task": 0,
                               "qty": 0.0, "load": 0.0, "ph": 0.0, "people": 0, "late": 0,
                               "over": 0, "missing": 0})
        a["task"] += x["task"]
        a["qty"] += x["qty"]
        a["load"] += x["load"]
        a["ph"] += x["ph"]
        a["late"] += x["late"]
        a["over"] += x["over"]
        a["missing"] += x["missing"]
        if x.get("start") and x.get("end") and x["people"] > 0:
            s = _event_dt(x["start"])
            e = _event_dt(x["end"], is_end=True)
            if s and e and e > s:
                group_intervals[k[1]].append((s, e, x["people"]))
    for k, a in agg.items():
        lo, hi = _period_bounds(k[0], gran)
        if lo is not None:
            a["people"], a["ph"] = _sweep(group_intervals[k[1]], lo, hi)
        for key in ("qty", "load", "ph", "people"):
            a[key] = round(a[key], 4)
    if src == "PACK" and pack_usage:
        # 包装按工作分钟槽精确还原：同一期间内取逐日人数峰值、人·时按日求和
        for k, a in agg.items():
            u = pack_usage.get(k[1])
            if not u:
                continue
            days = [d for d in u["minutes"] if _period(d.isoformat(), gran) == k[0]]
            a["people"] = max([u["peak"].get(d, 0) for d in days] or [0])
            a["ph"] = round(sum(u["minutes"].get(d, 0) for d in days) / 60, 4)

    periods = sorted({x["period"] for x in items},
                     key=lambda p: (p == "未排日期", p))
    total_load = defaultdict(float)
    for a in agg.values():
        total_load[a["group"]] += a["load"]
    groups = sorted({x["group"] for x in items}, key=lambda g: (-total_load[g], g))
    rows = sorted(agg.values(), key=lambda a: (periods.index(a["period"]), groups.index(a["group"])))

    # 包装负荷率：该期间包装工时 ÷ 该包装方式同期可用工时（人·时）。
    # 分母按各组自己的出勤小时 × 班次数 × 标准配员 × 期间自然日数；
    # 线边出货 / 未匹配货流等非包装班组没有产能约束，记为空不参与统计。
    rate_available = False
    if src == "PACK":
        cap_map = _pack_capacity_map(cfg)
        pk = next((r for r in (cfg or {}).get("rules") or []
                   if str(r.get("key") or "").upper() == "PK"), None)
        pack_label = str(((pk or {}).get("params") or {}).get("type_labels", {}).get("PACK")
                         or "包装班包装")
        for a in rows:
            if gkey == "pack_mode":
                c = cap_map.get(a["group"]) or {}
                cap_day = _f(c.get("hours_per_day"))
                manning = int(_f(c.get("std_manning") or 1, 1))
                pcal = c.get("calendar")
            elif a["group"] in (pack_label, "PACK"):
                cap_day = sum(_f(x.get("hours_per_day")) for x in cap_map.values())
                manning = sum(int(_f(x.get("std_manning") or 1, 1)) for x in cap_map.values())
                pcal = next((x.get("calendar") for x in cap_map.values() if x.get("calendar")), None)
            else:
                cap_day = 0.0
                manning = 0
                pcal = None
            # 阶段53：分母天数改为该组出勤日历下的期间出勤天数（非自然日）
            days = workcal.period_workdays(a["period"], gran, pcal) if pcal else _period_days(a["period"], gran)
            cap = cap_day * days if days > 0 else 0.0
            a["capacity_hours"] = round(cap, 2) if cap > 0 else None
            a["person_hours"] = round(a["ph"], 2) if cap > 0 else None
            # 分子用人·时（工时 × 同时占用人数），与分母的人·时口径一致
            a["rate"] = round(a["ph"] / cap * 100, 1) if cap > 0 else None
            # 实际需求配员 = 负荷率 × 标准配员，向上取整（如 28.8% × 30 ≈ 9 人）
            a["need_manning"] = (int(math.ceil(a["ph"] / cap * manning))
                                 if cap > 0 and manning > 0 else None)
            if cap > 0:
                rate_available = True

    # 每个期间的小计行（负荷走势）
    trend = [{"period": p, "label": period_label(p, gran),
              "load": round(sum(a["load"] for a in rows if a["period"] == p), 4),
              "qty": round(sum(a["qty"] for a in rows if a["period"] == p), 4),
              "task": sum(a["task"] for a in rows if a["period"] == p)} for p in periods]
    peak = max([x["load"] for x in trend] or [0]) or 1.0
    rated = [a for a in rows if a.get("capacity_hours")]
    rate_all = (round(sum(a["ph"] for a in rated) / sum(a["capacity_hours"] for a in rated) * 100, 1)
                if rated else None)

    return {
        "source": src, "source_label": SOURCE_META[src]["label"],
        "run_id": rid, "created_at": run.get("created_at", ""),
        "granularity": gran, "granularity_label": GRAN_META[gran],
        "group_by": gkey, "group_label": group_label,
        "date_basis": SOURCE_META[src]["date_basis"],
        "metric_labels": {"qty": SOURCE_META[src]["qty"], "load": SOURCE_META[src]["load"],
                          "extra": SOURCE_META[src]["extra"]},
        "rate_label": "负荷率",
        "need_manning_label": "实际需求配员",
        "rate_basis": "人·时（包装工时 × 占用人数）÷ 可用人·时（出勤小时 × 班次数 × 标准配员 × 期间出勤日数，按出勤日历跳过休息日）",
        "people_label": ("同时在岗人数" if src == "PACK" else
                         ("同时占用人数" if src == "APS" else "当日占用人次")),
        "rate_available": rate_available,
        "rows": rows, "periods": periods, "groups": groups, "trend": trend, "peak": peak,
        "summary": {"periods": len(periods), "groups": len(groups), "tasks": sum(a["task"] for a in rows),
                    "load": round(sum(a["load"] for a in rows), 4),
                    "qty": round(sum(a["qty"] for a in rows), 4),
                    "late": sum(a["late"] for a in rows), "over": sum(a["over"] for a in rows),
                    "missing": sum(a["missing"] for a in rows),
                    "person_hours": round(sum(a["ph"] for a in rows), 2),
                    "capacity": round(sum(a["capacity_hours"] for a in rated), 2), "rate": rate_all},
        "runs": available_runs(con), "error": "",
    }


def shortage(con, days=7, run_id="", include_forecast=False):
    """最近 N 天需生产的零件 → 其 BOM 展开后哪些子件库存不足。

    口径：以最近（或指定）MRP 批次的 L0 行取「需求交期在今天 ~ 今天+N-1」的成品作为需生产零件；
    按 (发行号, 父件) 沿 BOM 向下追溯全部子件行，只统计净需求 > 0 的子件。
    """
    days = int(days) if 1 <= int(days) <= 90 else 7
    if run_id:
        run = {"run_id": run_id, "created_at": ""}
    else:
        run = latest_run(con, "MRP")
    if not run or not run.get("run_id"):
        return {"run_id": "", "error": "还没有 MRP 计算结果，请先生成 MRP。",
                "parents": [], "items": [], "summary": {}}
    rid = run["run_id"]
    rows = store.rows(con, "SELECT * FROM mrp_detail WHERE run_id=?", (rid,))
    if not include_forecast:
        rows = [r for r in rows if int(_f(r.get("source_type"), 1)) != 2]
    today = dt.date.today()
    end = today + dt.timedelta(days=days - 1)
    lo, hi = today.isoformat(), end.isoformat()

    names = {r["code"]: r["name"] for r in store.rows(
        con, "SELECT code, MAX(name) AS name FROM material GROUP BY code")}
    lead = {r["code"]: _f(r.get("lead_days")) for r in store.rows(
        con, "SELECT code, MAX(lead_days) AS lead_days FROM material GROUP BY code")}

    # 车间归属（用户确认）：按需生产零件成品（L0）的工艺路线工作中心 → 出勤日历车间。
    # 子件多为外购件无工作中心，故以 prod_codes 的成品为准；链路同 MRP 二维汇总。
    shop_by_wc, shop_by_area, shops_all = config.calendar_shop_maps()
    wc_by_gid = {r["gid"]: str(r["name"] or "") for r in store.rows(
        con, "SELECT gid,name FROM work_center")}
    rl_wc_by_gid = {r["gid"]: r["wc_gid"] for r in store.rows(
        con, "SELECT gid,wc_gid FROM route_line")}
    wc_area_by_gid = {r["gid"]: str(r["location_gid"] or "") for r in store.rows(
        con, "SELECT gid,location_gid FROM work_center")}
    loc_by_gid = {r["gid"]: str(r["name"] or "") for r in store.rows(
        con, "SELECT gid,name FROM location")}
    route_shop = {}
    for r in store.rows(con, "SELECT inv_code,route_gid FROM mrp_detail WHERE run_id=?", (rid,)):
        code = str(r.get("inv_code") or "")
        if code in route_shop:
            continue
        wcgid = str(rl_wc_by_gid.get(str(r.get("route_gid") or ""), ""))
        wc = wc_by_gid.get(wcgid, "")
        area = loc_by_gid.get(wc_area_by_gid.get(wcgid, ""), "")
        shop = shop_by_wc.get(wc) or shop_by_area.get(area) or ""
        route_shop[code] = shop

    parents = {}
    for r in rows:
        if int(_f(r.get("level"))) != 0:
            continue
        due = str(r.get("due_date") or "")[:10]
        if not (lo <= due <= hi):
            continue
        key = (str(r.get("so_code") or ""), str(r.get("inv_code") or ""))
        p = parents.setdefault(key, {
            "so_code": key[0], "inv_code": key[1], "inv_name": names.get(key[1], ""),
            "due_date": due, "qty": 0.0, "short_kinds": 0, "so_type": int(_f(r.get("source_type"), 1)),
        })
        p["qty"] += _f(r.get("gross_qty"))

    children = defaultdict(list)
    for r in rows:
        children[(str(r.get("so_code") or ""), str(r.get("parent_code") or ""))].append(r)

    # 从 L0 出发逐层下探，收集所有后代子件行（同一发行号内追溯，避免跨订单串味）
    seen, front, descendants = set(), set(parents), []
    for _ in range(config.MAX_BOM_LEVEL + 1):
        nxt = set()
        for key in front:
            for r in children.get(key, []):
                ck = (str(r.get("so_code") or ""), str(r.get("inv_code") or ""))
                if ck in seen:
                    continue
                seen.add(ck)
                descendants.append(r)
                nxt.add(ck)
        if not nxt:
            break
        front = nxt

    agg = {}
    for r in descendants:
        net = _f(r.get("net_qty"))
        if net <= 0.0001:
            continue
        code = str(r.get("inv_code") or "")
        a = agg.setdefault(code, {
            "inv_code": code, "inv_name": names.get(code, ""), "net_qty": 0.0,
            "gross_qty": 0.0, "stock_qty": 0.0, "early_due": "", "rows": 0,
            "so_codes": set(), "parents": set(), "item_type": str(r.get("item_type") or ""),
            "lead_days": lead.get(code, 0.0), "levels": set(), "importers": set(),
        })
        a["net_qty"] += net
        a["gross_qty"] += _f(r.get("gross_qty"))
        a["stock_qty"] += _f(r.get("stock_qty"))
        a["rows"] += 1
        due = str(r.get("due_date") or "")[:10]
        if due and (not a["early_due"] or due < a["early_due"]):
            a["early_due"] = due
        a["so_codes"].add(str(r.get("so_code") or ""))
        a["parents"].add(str(r.get("parent_code") or ""))
        a["levels"].add(int(_f(r.get("level"))))
        if r.get("importer"):
            a["importers"].add(str(r.get("importer")))
        # 反向标志：直系父件若正好是 L0，则关联到该需生产零件；否则保留父件编码
        for pk in parents:
            if pk[0] == r.get("so_code") and pk[1] == r.get("parent_code"):
                a["parents"].add(pk[1])

    items = []
    for a in agg.values():
        # 需生产零件列表：优先取该缺件行直系父件中属于 L0 的；否则列出同发行号的全部 L0
        prod = sorted({p for p in a["parents"] if any(k[1] == p for k in parents)})
        if not prod:
            prod = sorted({k[1] for k in parents if k[0] in a["so_codes"]})
        pnames = sorted({names.get(p, "") for p in prod if p})
        # 车间按需生产成品取：多个成品时取第一个能归属到车间的（有序），全无则空
        shop = ""
        for p in sorted(set(prod)):
            if route_shop.get(p):
                shop = route_shop[p]
                break
        items.append({
            "inv_code": a["inv_code"], "inv_name": a["inv_name"], "shop": shop,
            "net_qty": round(a["net_qty"], 4), "gross_qty": round(a["gross_qty"], 4),
            "stock_qty": round(a["stock_qty"], 4), "early_due": a["early_due"],
            "rows": a["rows"], "so_count": len(a["so_codes"]),
            "so_codes": sorted(x for x in a["so_codes"] if x),
            "prod_codes": prod, "prod_names": pnames,
            "prod_text": "、".join(pnames) if pnames else "、".join(prod),
            "item_type": a["item_type"], "lead_days": a["lead_days"],
            "level": min(a["levels"]) if a["levels"] else 0,
            "importer": "、".join(sorted(a["importers"])),
        })
    items.sort(key=lambda x: (x["early_due"] or "9999", -x["net_qty"], x["inv_code"]))
    for it in items:
        for p in it["prod_codes"]:
            for k, pv in parents.items():
                if k[1] == p:
                    pv["short_kinds"] += 1
    plist = []
    for p in parents.values():
        p["qty"] = round(p["qty"], 4)
        p["shop"] = route_shop.get(p["inv_code"], "")
        plist.append(p)
    plist.sort(key=lambda x: (x["due_date"], x["inv_code"]))

    return {
        "run_id": rid, "created_at": run.get("created_at", ""),
        "date_from": lo, "date_to": hi, "days": days,
        "include_forecast": bool(include_forecast),
        "shops": shops_all,
        "parents": plist, "items": items,
        "summary": {
            "prod_kinds": len({p["inv_code"] for p in plist}),
            "prod_rows": len(plist), "short_kinds": len(items),
            "short_rows": sum(x["rows"] for x in items),
            "short_qty": round(sum(x["net_qty"] for x in items), 4),
            "so_count": len({s for x in items for s in x["so_codes"]}),
        },
        "error": "",
    }
