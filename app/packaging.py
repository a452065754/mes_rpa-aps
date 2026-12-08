"""第一步独立包装计划（不进 MRP、不进 APS）。

数据源：需求快照 demand（客户/仕向地/物料）+ 只读快照 goodsflow（HP_GOODSFLOW.BZFS）
+ 包装基础工时 pack_work（HP_BZGS.SPH/PY）。
所有分类、数量口径、工时/节拍公式均从 config/process_types.json 的 PK.params 读取。
"""
import datetime as dt
import json
import math
import uuid

from app import config, store, workcal, shiftcal


def _pk_params():
    cfg = config.load_process_types()
    for r in cfg.get("rules") or []:
        if str(r.get("key") or "").upper() == "PK":
            return r.get("params") or {}, cfg
    return {}, cfg


def zp_group_codes(con, params=None):
    """阶段77：ZP 包装装配件物料编码集合（来自 MES 物料组快照）。

    组编码取自 PK.params.child_group.zp_code（默认 ZP）；可用 zp_gid 进一步限定组。
    """
    cg = (params or {}).get("child_group") or {}
    code = str(cg.get("zp_code") or "ZP").strip().upper()
    gid = str(cg.get("zp_gid") or "").strip()
    sql = "SELECT DISTINCT inv_code FROM mrl_group WHERE UPPER(group_code)=?"
    args = [code]
    if gid:
        sql += " AND group_gid=?"
        args.append(gid)
    try:
        return set(str(r[0]) for r in con.execute(sql, args) if r[0])
    except Exception:
        return set()


def pack_child_of(con, inv_code, zp_codes, names=None):
    """返回该订单物料的包装子件 (code, name)。

    口径（用户 2026-11-26 确认）：
    - 物料在 ZP 组装配件 → 包装子件取 BOM 直接子件；多个子件取第一个有名称的（再退回第一条）；
    - 不在 ZP 组 → 包装子件就是物料本身。
    注意：包装工时始终用**总成物料本身**匹配 HP_BZGS，子件只用于标识包装报工对象。
    """
    code = str(inv_code or "")
    if code not in zp_codes:
        return code, str((names or {}).get(code) or "")
    kids = []
    try:
        kids = [str(r[0]) for r in con.execute(
            "SELECT child FROM bom WHERE parent=? ORDER BY rowid", (code,)) if r[0]]
    except Exception:
        kids = []
    if not kids:
        return code, str((names or {}).get(code) or "")
    named = [k for k in kids if (names or {}).get(k)]
    pick = named[0] if named else kids[0]
    return pick, str((names or {}).get(pick) or "")


def _find_team(plan, team_name):
    """在出勤方案里按名称找班组，返回 (shop, team)。"""
    target = str(team_name or "").strip()
    if not target:
        return None, None
    for shop in shiftcal.shop_list(plan):
        for t in shiftcal.teams_of(shop):
            if str(t.get("name") or "").strip() == target:
                return shop, t
    return None, None


def team_slot_timeline(plan, team_name, start_day, need_count):
    """按出勤班组日历生成 need_count 个可用分钟时点（datetime 列表）。

    完整复用 shiftcal：班次的上下班/休息段、按日期段切单双班（shift_periods）、
    出勤日规则（周/月/节假日/补班）都生效；返回 [] 表示班组不存在或无时段配置。
    """
    name = str(team_name or "").strip()
    if not name or need_count <= 0:
        return []
    out, d, guard = [], start_day, 0
    while len(out) < need_count and guard < 3660:
        guard += 1
        mplan = shiftcal.plan_for_date(plan, d)
        shop, team = _find_team(mplan, name)
        if not team:
            # 班组不在该方案日期配置里：按方案顶层再找一次（兼容老单套配置）
            shop, team = _find_team(plan, name)
        if not team:
            # 班组不存在：返回空，调用方回退旧时段逻辑（不要静默用总日历冒充班组）
            return []
        cal = shiftcal.team_calendar(mplan, shop, team)
        if cal and shiftcal.is_workday(d, cal):
            for ws, we in shiftcal.available_windows(d, cal):
                cur = ws
                while cur < we and len(out) < need_count:
                    out.append(cur)
                    cur += dt.timedelta(minutes=1)
        d += dt.timedelta(days=1)
    return out


def backward_slot_timeline(plan, team_name, cp, due_day, need_count):
    """生成截止到 due_day 的可用分钟，按「从晚到早」排列。

    用于倒推最迟启动生产时间：班组存在时走 shiftcal 的班次/休息段/出勤日；
    未关联班组（team_name 为空）或班组无时段时，走包装方式独立日历 cp。
    """
    if need_count <= 0:
        return []
    out, guard, d = [], 0, due_day
    name = str(team_name or "").strip()
    if name:
        while len(out) < need_count and guard < 3660:
            guard += 1
            mplan = shiftcal.plan_for_date(plan, d)
            shop, team = _find_team(mplan, name)
            if not team:
                shop, team = _find_team(plan, name)
            if team:
                cal = shiftcal.team_calendar(mplan, shop, team)
                if cal and shiftcal.is_workday(d, cal):
                    for ws, we in reversed(shiftcal.available_windows(d, cal)):
                        cur = we - dt.timedelta(minutes=1)
                        while cur >= ws and len(out) < need_count:
                            out.append(cur)
                            cur -= dt.timedelta(minutes=1)
            d -= dt.timedelta(days=1)
        if len(out) >= need_count:
            return out
        # 班组无可用时段时回退独立日历，避免返回空导致最迟开工缺失

    minutes = max(1, int(cp.get("minutes") or 480))
    sh, sm = int(cp.get("sh") or 8), int(cp.get("sm") or 0)
    cfg = cp.get("calendar") or {}
    days, d = [], due_day
    for _ in range(3660):
        if workcal.is_workday(d, cfg):
            days.append(d)
        if len(days) * minutes >= need_count:
            break
        d -= dt.timedelta(days=1)
    for day in reversed(days):
        base = dt.datetime.combine(day, dt.time(0, 0)) + dt.timedelta(hours=sh, minutes=sm)
        for m in range(minutes - 1, -1, -1):
            out.append(base + dt.timedelta(minutes=m))
            if len(out) >= need_count:
                return out
    return out


def _need_minutes(task):
    return max(1, int(math.ceil(float(task.get("hours") or 0) * 60)))


def _need_people(task):
    return max(1, int(math.ceil(float(task.get("spec_py") or 1))))


def _latest_start_of(task, cp, plan, team):
    """从交期倒推该任务的最迟启动生产时间，精确到分钟。"""
    # 阶段90：倒推基准改为「最迟完工日」=取货日−finish_ahead_days，老任务无该字段时回退取货日
    due = str(task.get("latest_finish") or task.get("due_date") or "")[:10]
    if not due:
        return ""
    try:
        due_day = dt.date.fromisoformat(due)
    except ValueError:
        return ""
    mins = _need_minutes(task)
    tl = backward_slot_timeline(plan, team, cp, due_day, mins + 2)
    if len(tl) >= mins:
        return tl[mins - 1].strftime("%Y-%m-%d %H:%M")
    return ""


def _stock_maps(con):
    """分件可用库存口径与 MRP 一致：stock_balance.qty − material.safe_qty。"""
    mat = {}
    for r in store.rows(con, "SELECT code,gid,safe_qty FROM material"):
        mat[str(r.get("code") or "")] = r
    stock = {}
    for r in store.rows(con, "SELECT mrl_gid,qty FROM stock_balance"):
        stock[str(r.get("mrl_gid") or "")] = float(r.get("qty") or 0)
    return mat, stock


def _bom_usage_map(con):
    usage = {}
    for r in store.rows(con, "SELECT parent,child,qty FROM bom"):
        usage[(str(r.get("parent") or ""), str(r.get("child") or ""))] = float(r.get("qty") or 0)
    return usage


def pack_flow_index(con, params):
    """构建货流/工时索引，供 MRP 逐行匹配包装工时（与 generate 同口径）。"""
    keys = params.get("flow_match_keys") or ["cus_code", "sxd_name", "inv_code"]
    flow = {}
    for g in store.rows(con, "SELECT * FROM goodsflow"):
        flow.setdefault(tuple(str(g.get(x) or "") for x in keys), g)
    work_gid, work_name = {}, {}
    for w in store.rows(con, "SELECT * FROM pack_work ORDER BY created_at DESC"):
        work_gid.setdefault((str(w.get("des_gid") or ""), str(w.get("inv_code") or "")), w)
        work_name.setdefault((str(w.get("des_name") or ""), str(w.get("inv_code") or "")), w)
    return {"keys": keys, "flow": flow, "work_gid": work_gid, "work_name": work_name}


def pack_work_spec(d, params, idx):
    """阶段92：按 demand 行完整字段匹配包装工时规格 (sph, py, mode, is_pack)。

    口径与 packaging.generate 完全一致：
    flow_match_keys 匹配 goodsflow → bzfs → type_by_bzfs='PACK' →
    pack_work (des_gid,inv_code) 精确 → (des_name,inv_code) 兜底 → final_fallback → 默认工时。
    非包装件返回 is_pack=False，不做任何提前量。d 为 demand 行（dict/Row）。
    """
    d = dict(d)  # 兼容 sqlite3.Row（audit 用 Row，无 .get）
    keys = idx["keys"]
    wt = params.get("worktime") or {}
    type_map = {str(k): str(v) for k, v in (params.get("type_by_bzfs") or {}).items()}
    fb_names = {str(k): str(v) for k, v in (wt.get("fallback_by_bzfs") or {}).items()}
    final_name = str(wt.get("final_fallback") or "")
    k = tuple(str(d.get(x) or "") for x in keys)
    g = idx["flow"].get(k)
    bzfs = int(_f(g.get("bzfs"), -1)) if g else -1
    mode = str(fb_names.get(str(bzfs), "") or "").strip()
    if not g or type_map.get(str(bzfs)) != "PACK":
        return 0.0, 0.0, mode, False
    code = str(d.get("inv_code") or "")
    w = idx["work_gid"].get((str(g.get("des_gid") or ""), code))
    if not w:
        fb = fb_names.get(str(bzfs), final_name)
        w = idx["work_name"].get((fb, code))
    if w:
        return float(w.get("sph") or 0), float(w.get("py") or 0), mode, True
    return float(wt.get("default_sph") or 0), float(wt.get("default_py") or 0), mode, True


def pack_workdays(qty, spec, params, cap=None):
    """阶段92：把某成品该批量的包装工时折算成占用的生产天数（自然日，向上取整）。

    口径（用户 2026-11-27 修正）：包装启动日 ≠ 包装最迟完工日——有些包装批量工时可不短，
    必须把包装本身占用的天数计入前道子件交期提前量。
      工时小时 = qty × SPH / PY / 60   （SPH=分钟/件，PY=配员，与 packaging.generate 同口径）
      日可用分钟 = 单班小时 × 60 × (单班1 / 双班2)
      生产天数 = ceil(工时小时 × 60 / 日可用分钟)，再受 pack_workdays_max 上限截断。
    未匹配工时（sph/py<=0）返回 0——不臆造提前量，避免误判。
    """
    if qty <= 0 or not spec or len(spec) < 4 or not spec[3]:
        return 0
    sph, py, mode = spec[0], spec[1], spec[2]
    if sph <= 0 or py <= 0:
        return 0
    cap = cap if cap is not None else (params.get("capacity") or {})
    c = dict(cap)
    c.update((cap.get("by_mode") or {}).get(mode) or {})
    hours = float(c.get("shift_hours") or 8)
    double = str(c.get("shift_mode") or "SINGLE").upper() == "DOUBLE"
    day_minutes = max(1, int(round(hours * 60 * (2 if double else 1))))
    work_hours = float(qty) * float(sph) / float(py) / 60.0
    days = int(math.ceil(work_hours * 60.0 / day_minutes))
    try:
        cap_days = max(0, min(30, int(float(params.get("pack_workdays_max", 30) or 0))))
    except (TypeError, ValueError):
        cap_days = 30
    return max(0, min(cap_days, days))


def _f(v, default=0.0):
    try:
        return float(v) if v not in (None, "", "NULL") else default
    except (TypeError, ValueError):
        return default


def pack_modes(params):
    """包装班产能分组：来自 worktime.fallback_by_bzfs 的方式名（0=国内/1=海外/3=涂装），
    并并入 capacity.by_mode 里手工新增的组；顺序稳定。"""
    wt = params.get("worktime") or {}
    names = []
    for v in (wt.get("fallback_by_bzfs") or {}).values():
        s = str(v or "").strip()
        if s and s not in names:
            names.append(s)
    for k in ((params.get("capacity") or {}).get("by_mode") or {}):
        if k not in names:
            names.append(k)
    return names


def _slot_dt(idx, sh, sm, minutes_per_day, workdays):
    """第 idx 个上岗分钟 → 实际日期时间（按该组出勤窗口与出勤日历切天）。

    day=idx//minutes_per_day 是「第几个出勤日」（非自然日），从 workdays 取真实日期，
    休息日不占排程槽位（阶段53）。
    """
    day = idx // minutes_per_day
    off = idx % minutes_per_day
    if day >= len(workdays):
        # 兜底：预生成的工作日列表不够长时按自然日顺延，避免越界
        d = workdays[-1] + dt.timedelta(days=day - len(workdays) + 1) if workdays else dt.date.today()
    else:
        d = workdays[day]
    base = dt.datetime.combine(d, dt.time(0, 0))
    return base + dt.timedelta(hours=sh, minutes=sm + off)


def _calc(formula, sph, py, qty):
    """只接受参数里约定的公式名，不 eval 任意字符串。返回 None=未知公式。

    SPH 语义 = 单件耗用分钟数（MINUTES_PER_PIECE，阶段 45 用户最终确认）；PY = 配员。
    节拍秒 = SPH * 60 / PY；产能件/小时 = 60 * PY / SPH；工时小时 = QTY * SPH / PY / 60。
    保留 SPH/PY、SPH*3600/PY 等旧公式名仅为兼容历史参数（秒/件、小时/件口径），不推荐使用。
    """
    f = str(formula or "").upper().replace(" ", "")
    # 当前口径：SPH = 分钟/件（阶段 45）
    if f == "SPH*60/PY":
        return (sph * 60.0 / py) if py else 0.0
    if f == "60*PY/SPH":
        return (60.0 * py / sph) if sph else 0.0
    if f == "QTY*SPH/PY/60":
        return (qty * sph / py / 60.0) if py else 0.0
    # 历史兼容：SPH = 秒/件（阶段 42）
    if f == "SPH/PY":
        return (sph / py) if py else 0.0
    if f == "SPH":
        return sph
    if f == "3600*PY/SPH":
        return (3600.0 * py / sph) if sph else 0.0
    if f == "QTY*SPH/PY/3600":
        return (qty * sph / py / 3600.0) if py else 0.0
    if f == "QTY*SPH/3600":
        return qty * sph / 3600.0
    # 历史兼容：SPH = 小时/件（阶段 41）
    if f == "SPH*3600/PY":
        return (sph * 3600.0 / py) if py else 0.0
    if f == "SPH*3600":
        return sph * 3600.0
    if f == "PY/SPH":
        return (py / sph) if sph else 0.0
    if f == "1/SPH":
        return (1.0 / sph) if sph else 0.0
    if f == "QTY*SPH/PY":
        return (qty * sph / py) if py else 0.0
    if f == "QTY*SPH":
        return qty * sph
    return None


def _append_note(task, text):
    text = str(text or "").strip()
    if not text:
        return
    old = str(task.get("note") or "")
    if text in old:
        return
    task["note"] = (old + "；" + text).strip("；")


def _fmt_num(value):
    return ("%.2f" % float(value or 0)).rstrip("0").rstrip(".")


def _effective_due(task):
    """调整窗口锚点：交期与最迟启动取更早者。

    交期在前是基础；但后交期、耗时长的任务若最迟启动已逼近当前日期，
    也要按最迟启动日提前进入排程窗口。
    """
    due = str(task.get("latest_finish") or task.get("due_date") or "")[:10] or "9999"
    latest = str(task.get("latest_start") or "")[:10]
    return min(due, latest) if latest else due


def _stock_ready(task):
    """分件齐套优先：缺口为 0 排前，缺口>0 排后。"""
    return 0 if float(task.get("child_short_qty") or 0) <= 0 else 1


def _reorder_candidates(packs):
    """超期时的调整顺序：最迟启动窗口内，齐套优先、慢件优先。"""
    return sorted(packs, key=lambda t: (
        t["so_type"], _effective_due(t), _stock_ready(t),
        -float(t.get("beat") or 0), -_need_minutes(t), t["inv_code"], t["so_code"],
    ))


def _schedule_pack(packs, cp, timeline, workdays, mode_name=""):
    """按当前顺序正排一组包装任务，写入 plan_start/plan_end/late。"""
    usage = {}
    mins_day, std, sh, sm = cp["minutes"], cp["std_manning"], cp["sh"], cp["sm"]
    for t in packs:
        need = _need_people(t)
        mins = _need_minutes(t)
        t["need_people"] = need
        t["plan_start"] = ""
        t["plan_end"] = ""
        t["late"] = 0
        if need > std:
            t["over_cap"] = 1
            _append_note(t, "单任务配员%d>%s标准配员%d" % (need, mode_name or "本方式", std))
            continue
        t["over_cap"] = 0
        start_idx = 0
        while True:
            ok = True
            for m in range(start_idx, start_idx + mins):
                if not timeline and m % mins_day >= mins_day:
                    start_idx += mins_day - (start_idx % mins_day)
                    ok = False
                    break
                if usage.get(m, 0) + need > std:
                    start_idx = m + 1
                    ok = False
                    break
            if ok:
                break
        for m in range(start_idx, start_idx + mins):
            usage[m] = usage.get(m, 0) + need
        if timeline and start_idx + mins <= len(timeline):
            t["plan_start"] = timeline[start_idx].strftime("%Y-%m-%d %H:%M")
            t["plan_end"] = timeline[start_idx + mins - 1].strftime("%Y-%m-%d %H:%M")
        else:
            t["plan_start"] = _slot_dt(start_idx, sh, sm, mins_day, workdays).strftime("%Y-%m-%d %H:%M")
            t["plan_end"] = _slot_dt(start_idx + mins - 1, sh, sm, mins_day, workdays).strftime("%Y-%m-%d %H:%M")
        deadline = str(t.get("latest_finish") or t.get("due_date") or "")[:10]
        if deadline and t["plan_end"][:10] > deadline:
            t["late"] = 1
    return usage


def _schedule_counts(packs):
    return {"scheduled": sum(1 for t in packs if t.get("plan_start")),
            "over_cap": sum(1 for t in packs if int(t.get("over_cap") or 0) == 1),
            "late": sum(1 for t in packs if int(t.get("late") or 0) == 1)}


def _snapshot_schedule(packs):
    return [(t.get("plan_start"), t.get("plan_end"), t.get("late"), t.get("over_cap")) for t in packs]


def _restore_schedule(packs, snap):
    for t, (ps, pe, late, over) in zip(packs, snap):
        t["plan_start"], t["plan_end"] = ps, pe
        t["late"], t["over_cap"] = late, over


def generate(con, mid=None):
    """按需求批次生成包装计划；重复生成会替换该 mid 的旧结果。"""
    params, cfg = _pk_params()
    ahead_days = config.finish_ahead_days()
    if not params.get("enabled", True):
        raise ValueError("包装计划已在工艺参数里关闭（PK.params.enabled=false）")
    if not mid:
        row = con.execute("SELECT mid FROM demand_batch ORDER BY created_at DESC LIMIT 1").fetchone()
        mid = row[0] if row else None
    if not mid:
        raise ValueError("没有需求批次，请先执行【提取订单】")

    batch_row = con.execute("SELECT batch FROM demand_batch WHERE mid=?", (mid,)).fetchone()
    batch = batch_row[0] if batch_row else ""
    demands = store.rows(con, "SELECT * FROM demand WHERE mid=? AND qty>0 ORDER BY due_date,inv_code,row_no", (mid,))
    # 默认不计算预示订单（so_type=2）；参数 PK.params.exclude_forecast=false 时纳入
    exclude_forecast = bool(params.get("exclude_forecast", True))
    if exclude_forecast:
        demands = [d for d in demands if int(float(d.get("so_type") or 1)) != 2]
    if not demands:
        raise ValueError("该需求批次没有可计算的需求行（若已排除预示，可关闭排除开关后重试）")

    # 货流：按参数指定的键匹配（默认 客户 + 仕向地 + 物料），同键取第一条
    keys = params.get("flow_match_keys") or ["cus_code", "sxd_name", "inv_code"]
    flow = {}
    for g in store.rows(con, "SELECT * FROM goodsflow"):
        k = tuple(str(g.get(x) or "") for x in keys)
        flow.setdefault(k, g)
    # 包装工时：精确 (仕向地GID, 物料)；兜底 (仕向地名, 物料)
    work_gid, work_name = {}, {}
    for w in store.rows(con, "SELECT * FROM pack_work ORDER BY created_at DESC"):
        work_gid.setdefault((str(w.get("des_gid") or ""), str(w.get("inv_code") or "")), w)
        work_name.setdefault((str(w.get("des_name") or ""), str(w.get("inv_code") or "")), w)

    wt = params.get("worktime") or {}
    type_map = {str(k): str(v) for k, v in (params.get("type_by_bzfs") or {}).items()}
    labels = params.get("type_labels") or {}
    fb_names = {str(k): str(v) for k, v in (wt.get("fallback_by_bzfs") or {}).items()}
    final_name = str(wt.get("final_fallback") or "")
    line_cfg = params.get("line_side") or {}
    line_label = labels.get("LINE", "线边出货")

    # 阶段77：ZP 组装配件判定包装子件（工时仍用总成物料本身，子件仅用于标识报工对象）
    zp_codes = zp_group_codes(con, params)
    name_by_code = {}
    for r in store.rows(con, "SELECT code,name FROM material"):
        name_by_code[str(r["code"] or "")] = str(r["name"] or "")
    # 阶段89：分件库存按 MRP 同一结存口径（stock_balance − 安全库存）判断
    mat_by_code, stock_by_gid = _stock_maps(con)
    bom_usage = _bom_usage_map(con)

    cap = params.get("capacity") or {}
    cap_enabled = bool(cap.get("enabled", True))
    by_mode = cap.get("by_mode") or {}
    mode_names = pack_modes(params)

    def _mode_cap(mode):
        """某包装方式实际生效的产能参数：组内字段覆盖顶层默认值（阶段49）。"""
        c = dict(cap)
        c.update(by_mode.get(mode) or {})
        hours = float(c.get("shift_hours") or 8)
        double = str(c.get("shift_mode") or "SINGLE").upper() == "DOUBLE"
        people = int(float(c.get("std_manning") or 10))
        st = str(c.get("start_time") or "08:00")
        minutes = max(1, int(round(hours * 60 * (2 if double else 1))))
        try:
            sh, sm = [int(x) for x in st.split(":")[:2]]
        except (ValueError, IndexError):
            sh, sm = 8, 0
        return {"enabled": bool(c.get("enabled", True)), "shift_hours": hours,
                "shifts": 2 if double else 1, "std_manning": people,
                "start_time": st, "minutes": minutes, "sh": sh, "sm": sm,
                "team": str(c.get("team") or "").strip(),
                "calendar": workcal.resolve_config(cap, mode)}

    run_id = "PACK" + dt.datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4].upper()
    now = dt.datetime.now().isoformat(timespec="seconds")
    tasks = []
    by_type = {}
    hit_flow = hit_work = 0
    for d in demands:
        k = tuple(str(d.get(x) or "") for x in keys)
        g = flow.get(k)
        bzfs = -1
        if g:
            try:
                bzfs = float(g.get("bzfs") or 0)
            except (TypeError, ValueError):
                bzfs = 0
            hit_flow += 1
        tkey = type_map.get(str(int(bzfs))) if g else "NONE"
        label = labels.get(tkey, tkey)
        by_type[label] = by_type.get(label, 0) + 1

        if str(params.get("qty_formula") or "").upper() == "ORDER_QTY_MINUS_COMPLETE_QTY":
            pack_qty = max(0.0, float(d.get("order_qty") or 0) - float(d.get("done_qty") or 0))
        else:
            pack_qty = float(d.get("qty") or 0)
        order_qty = float(d.get("order_qty") or 0)
        done_qty = float(d.get("done_qty") or 0)

        sph = py = 0.0
        spec_source = ""
        pack_mode = ""
        des_name = str(g.get("sxd_name") or "") if g else ""
        if tkey == "PACK":
            # 阶段49：包装方式 = BZFS 对应的班组名（0国内/1海外/3涂装）；未配置则归「其他包装」
            pack_mode = str(fb_names.get(str(int(bzfs)), "") or "").strip() or "其他包装"
            w = None
            if g:
                w = work_gid.get((str(g.get("des_gid") or ""), str(d.get("inv_code") or "")))
                if w:
                    spec_source = "货流仕向地精确匹配"
                else:
                    fb = fb_names.get(str(int(bzfs)), final_name)
                    w = work_name.get((fb, str(d.get("inv_code") or "")))
                    if w:
                        spec_source = "BZFS 兜底：" + fb
            if not w:
                w = work_name.get((final_name, str(d.get("inv_code") or "")))
                if w:
                    spec_source = "最终兜底：" + final_name
            if w:
                hit_work += 1
                sph = float(w.get("sph") or 0)
                py = float(w.get("py") or 0)
            else:
                spec_source = "未匹配包装工时，使用默认"
                sph = float(wt.get("default_sph") or 0)
                py = float(wt.get("default_py") or 0)

            beat = _calc(wt.get("beat_formula"), sph, py, pack_qty)
            capacity = _calc(wt.get("capacity_formula"), sph, py, pack_qty)
            hours = _calc(wt.get("hours_formula"), sph, py, pack_qty)
            if beat is None:
                beat = (sph * 60.0 / py) if py else 0.0
            if capacity is None:
                capacity = (60.0 * py / sph) if sph else 0.0
            if hours is None:
                hours = pack_qty * sph / py / 60.0 if py else 0.0
            resource = str(wt.get("resource_prefix") or "") + (spec_source.split("：")[-1] if "：" in spec_source else des_name or final_name)
            note = ""
        else:
            # 线边出货 / 未匹配：不排包装工时；母件完工即出货
            beat = capacity = hours = 0.0
            resource = ""
            note = str(line_cfg.get("note") or line_label) if tkey == "LINE" else "货流未匹配，未取包装工时"

        # 用户 11:42 口径：包装 N = 物流取货日期(DGETDATE/extract_date)，不是 MRP 的交货日期。
        due = str(d.get("extract_date") or d.get("due_date") or "")[:10]
        try:
            latest_finish = (dt.date.fromisoformat(due) - dt.timedelta(days=ahead_days)).isoformat()
        except ValueError:
            latest_finish = due
        inv_code = str(d.get("inv_code") or "")
        child_code, child_name = pack_child_of(con, inv_code, zp_codes, name_by_code)
        # ZP 组按 BOM 单位用量折算分件需求；非 ZP 组分件就是订单物料本身
        child_unit = 1.0
        if inv_code in zp_codes:
            child_unit = float(bom_usage.get((inv_code, child_code)) or 0) or 1.0
        mat = mat_by_code.get(child_code) or {}
        child_avail = max(stock_by_gid.get(str(mat.get("gid") or ""), 0.0)
                          - float(mat.get("safe_qty") or 0), 0.0)
        child_short = max(float(pack_qty) * child_unit - child_avail, 0.0)
        tasks.append({
            "run_id": run_id, "mid": mid, "batch": batch, "created_at": now,
            "pack_child_code": child_code, "pack_child_name": child_name,
            "so_code": str(d.get("so_code") or ""), "inv_code": str(d.get("inv_code") or ""),
            "inv_name": str(d.get("inv_name") or ""), "cus_code": str(d.get("cus_code") or ""),
            "cus_name": str(d.get("cus_name") or ""), "sxd_name": str(d.get("sxd_name") or ""),
            "so_type": int(float(d.get("so_type") or 1)),
            "bzfs": bzfs, "flow_des_name": des_name, "pack_type": label, "pack_mode": pack_mode,
            "order_qty": order_qty, "done_qty": done_qty, "pack_qty": pack_qty,
            "spec_sph": sph, "spec_py": py, "beat": round(beat, 4),
            "capacity": round(capacity, 4), "hours": round(hours, 4),
            "resource": resource, "spec_source": spec_source, "note": note,
            "due_date": due, "latest_finish": latest_finish,
            "plan_start": "", "plan_end": "",
            "need_people": 0, "over_cap": 0, "late": 0,
            "latest_start": "", "late_start": 0,
            "child_stock_qty": round(child_avail, 4), "child_short_qty": round(child_short, 4),
            "pack_delay": 0, "adjust": 0, "warn": "",
        })

    # 阶段49：按包装方式拆分人力池——国内包装 / 海外包装 / 涂装包装各自独立出勤窗口与配员，
    # 同一时刻各组占用只受本组上限约束，互不挤占。阶段89：先正排，再按「同交期节拍慢的提前、
    # 节拍快的后延」做一次让位重排；同时倒推最迟启动生产时间并检查分件库存。
    default_cap = _mode_cap("")
    sched = {"scheduled": 0, "over_cap": 0, "late": 0, "enabled": cap_enabled,
             "finish_ahead_days": ahead_days,
             "latest_miss": 0, "child_short": 0, "pack_delay": 0, "adjusted": 0,
             "shift_hours": default_cap["shift_hours"], "shifts": default_cap["shifts"],
             "std_manning": default_cap["std_manning"], "modes": mode_names, "by_mode": {}}
    if cap_enabled:
        calendar_plan = config.load_calendar_plan()
        packs_by_mode = {}
        for t in tasks:
            if t["hours"] > 0:
                packs_by_mode.setdefault(t["pack_mode"] or "其他包装", []).append(t)
        mode_order = mode_names + sorted(k for k in packs_by_mode if k not in mode_names)
        for mode in mode_order:
            packs = packs_by_mode.get(mode) or []
            cp = _mode_cap(mode)
            info = {"enabled": cp["enabled"], "std_manning": cp["std_manning"],
                    "shift_hours": cp["shift_hours"], "shifts": cp["shifts"],
                    "start_time": cp["start_time"], "tasks": len(packs),
                    "scheduled": 0, "over_cap": 0, "late": 0,
                    "latest_miss": 0, "child_short": 0, "pack_delay": 0, "adjusted": 0}
            sched["by_mode"][mode] = info
            if not cp["enabled"]:
                for t in packs:
                    _append_note(t, "本包装方式产能约束已关闭")
                continue

            packs.sort(key=lambda t: (t["so_type"], t["due_date"] or "9999",
                                      _stock_ready(t), t["inv_code"]))
            # 阶段53：预生成足够长的工作日列表（跳过休息日），slot 的 day 索引改指向出勤日
            workdays = workcal.workday_list(dt.date.today(), max(800, len(packs) * 3 + 60),
                                            cp["calendar"])
            # 阶段77：关联班组后改用班组日历时段（班次上下班/休息段、单双班按日期段、出勤日）。
            team = cp.get("team") or ""
            total_minutes = sum(_need_minutes(t) for t in packs)
            timeline = team_slot_timeline(calendar_plan, team, dt.date.today(),
                                          max(60, total_minutes + 2 * cp["minutes"])) if team else []
            info["team"] = team
            info["team_slots"] = len(timeline)

            # 最迟启动生产时间：按交期倒推，班组优先，未关联/无时段用本方式独立日历
            for t in packs:
                t["latest_start"] = _latest_start_of(t, cp, calendar_plan, team)

            # 第一遍：按原顺序正排
            base_order = list(packs)
            base_snap = _snapshot_schedule(packs)
            _schedule_pack(packs, cp, timeline, workdays, mode)
            base_counts = _schedule_counts(packs)

            # 第二遍：有超期时，按「交期在前 + 最迟启动窗口 + 齐套优先 + 慢件优先」重排。
            # 不再只看同交期：后交期但耗时长的任务若最迟启动已逼近，也可前移；
            # 富余任务（最迟启动靠后）可后延，只要仍在最迟启动前完成。
            if base_counts["late"]:
                reordered = _reorder_candidates(packs)
                if reordered != base_order:
                    packs[:] = reordered
                    _schedule_pack(packs, cp, timeline, workdays, mode)
                    trial_counts = _schedule_counts(packs)
                    if trial_counts["late"] >= base_counts["late"]:
                        # 让位没有减少超期就恢复原排法，避免无谓延期
                        packs[:] = base_order
                        _restore_schedule(packs, base_snap)
                    else:
                        base_pos = {id(t): i for i, t in enumerate(base_order)}
                        for i, t in enumerate(packs):
                            old = base_pos[id(t)]
                            if old == i:
                                continue
                            t["adjust"] = 1
                            if i < old:
                                reason = ("有超期风险，按最迟启动前移"
                                          if _effective_due(t) < (t["due_date"] or "9999")
                                          else "节拍较慢，提前让位")
                                _append_note(t, reason)
                            else:
                                _append_note(t, "产能让位已后延，仍须在最迟启动前完成")

            info.update(_schedule_counts(packs))

            # 阶段89：正排预警 + 分件库存预警
            for t in packs:
                warns = []
                t["late_start"] = 0
                if t["plan_start"] and t["latest_start"] and t["plan_start"] > t["latest_start"]:
                    t["late_start"] = 1
                    warns.append("开工%s晚于最迟启动%s" % (t["plan_start"], t["latest_start"]))
                if int(t["late"] or 0) == 1:
                    warns.append("计划完工晚于最迟完工%s（取货%s）"
                                 % (t.get("latest_finish") or t["due_date"], t["due_date"]))
                short = float(t["child_short_qty"] or 0)
                if short > 0:
                    t["pack_delay"] = 1
                    ls = t["latest_start"] or t["due_date"] or "最迟生产前"
                    warns.append("分件可用不足%s，当日无法生产；包装计划延后，最迟在%s前入库"
                                 % (_fmt_num(short), ls))
                if t["late_start"] and int(t["late"] or 0) == 1:
                    warns.append("已错过包装窗口，需加急分件或加人/加班")
                t["warn"] = "；".join(warns)
                if t["warn"]:
                    _append_note(t, t["warn"])

            info["latest_miss"] = sum(1 for t in packs if int(t.get("late_start") or 0) == 1)
            info["child_short"] = sum(1 for t in packs if float(t.get("child_short_qty") or 0) > 0)
            info["pack_delay"] = sum(1 for t in packs if int(t.get("pack_delay") or 0) == 1)
            info["adjusted"] = sum(1 for t in packs if int(t.get("adjust") or 0) == 1)
            for k in ("scheduled", "over_cap", "late", "latest_miss", "child_short", "pack_delay", "adjusted"):
                sched[k] += info[k]
    else:
        for t in tasks:
            if t["hours"] > 0:
                _append_note(t, "产能约束已关闭")

    # 线边出货 / 未匹配货流 / 未排程任务也要暴露分件缺口，避免只看包装班时漏掉催料
    for t in tasks:
        short = float(t.get("child_short_qty") or 0)
        if short <= 0:
            continue
        t["pack_delay"] = 1
        if not t.get("warn"):
            ls = t.get("latest_start") or t.get("due_date") or "最迟生产前"
            t["warn"] = "分件可用不足%s，当日无法生产；包装计划延后，最迟在%s前入库" % (
                _fmt_num(short), ls)
            _append_note(t, t["warn"])
    sched["child_short"] = sum(1 for t in tasks if float(t.get("child_short_qty") or 0) > 0)
    sched["pack_delay"] = sum(1 for t in tasks if int(t.get("pack_delay") or 0) == 1)

    cols = ("run_id", "mid", "batch", "created_at", "so_code", "inv_code", "inv_name",
            "cus_code", "cus_name", "sxd_name", "so_type", "bzfs", "flow_des_name", "pack_type", "pack_mode",
            "order_qty", "done_qty", "pack_qty", "spec_sph", "spec_py", "beat", "capacity",
            "hours", "resource", "spec_source", "note", "due_date", "latest_finish",
            "plan_start", "plan_end",
            "need_people", "over_cap", "late", "pack_child_code", "pack_child_name",
            "latest_start", "late_start", "child_stock_qty", "child_short_qty",
            "pack_delay", "adjust", "warn")
    placeholders = ",".join("?" for _ in cols)
    rows = [tuple(t[c] for c in cols) for t in tasks]

    with store.tx() as txcon:
        txcon.execute("DELETE FROM pack_task WHERE mid=?", (mid,))
        txcon.executemany(
            f"INSERT INTO pack_task({','.join(cols)}) VALUES ({placeholders})", rows,
        )
        txcon.execute(
            "INSERT INTO pack_run(run_id,created_at,mid,batch,task_count,params) VALUES (?,?,?,?,?,?)",
            (run_id, now, mid, batch, len(tasks), json.dumps(params, ensure_ascii=False)),
        )
    return {"run_id": run_id, "mid": mid, "batch": batch, "rows": len(tasks),
            "by_type": by_type, "flow_hit": hit_flow, "worktime_hit": hit_work, "sched": sched}
