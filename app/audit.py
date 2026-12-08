"""MRP 独立复算对账：不调用 Planner.run_mrp，从快照重新推导并与落库结果逐字段比对。

回答"保持现状怎么验证算得对"：任何人都能重算一遍，验证计算过程与落库结果自洽、可复现。
"""
import collections
import datetime as dt
import json


def _f(v, d=0.0):
    try:
        return float(v) if v not in (None, "", "NULL") else d
    except (TypeError, ValueError):
        return d


def _parse_day(s):
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(str(s)[:10], fmt).date()
        except ValueError:
            pass
    return dt.date(2026, 1, 1)


FIELDS = ["level", "inv_code", "gross_qty", "stock_qty", "net_qty", "due_date",
          "due_ts", "plan_start", "lead_days", "source_type", "item_type", "so_code", "parent_code"]


def audit_run(con, run_id):
    """对指定 MRP run_id 独立复算，返回结构化对账报告。"""
    con.row_factory = __import__("sqlite3").Row
    run = con.execute("SELECT * FROM mrp_run WHERE run_id=?", (run_id,)).fetchone()
    if not run:
        return {"ok": False, "error": "找不到 MRP 批次 " + str(run_id)}
    params = json.loads(run["params"])
    mid = params.get("mid")
    date_field = str(params.get("date_field") or "pickup").lower()
    ahead_days = int(params.get("finish_ahead_days") or 2)
    # 阶段94：MRP 回归纯 BOM 层级倒推，包装计划是另一套逻辑。
    # 从冻结参数读顶层工时倒推开关（与主算同口径独立复算计划开工日）。
    top_worktime = bool(params.get("mrp_top_worktime", False))
    workday_hours = float(params.get("top_workday_hours") or 8)
    worktime_max_days = float(params.get("top_worktime_max_days") or 365)

    mat = {r["code"]: dict(r) for r in con.execute("SELECT * FROM material")}
    # 阶段81：库存校验与 MRP 扣库同口径（结存 stock_balance）
    stock = {r["mrl_gid"]: _f(r["qty"]) for r in con.execute("SELECT mrl_gid,qty FROM stock_balance")}
    bom = collections.defaultdict(list)
    for r in con.execute("SELECT * FROM bom"):
        bom[r["parent"]].append(dict(r))
    route = {}
    for r in con.execute("SELECT * FROM route_product WHERE is_default=0"):
        route.setdefault(r["material_gid"], r["route_gid"])
    for r in con.execute("SELECT * FROM route_product WHERE is_default=1"):
        route[r["material_gid"]] = r["route_gid"]
    # 阶段94：默认路线各工序节拍秒/件之和（顶层计划开工按数量×工时倒推）
    ops_by_route = collections.defaultdict(list)
    for r in con.execute("SELECT * FROM route_op ORDER BY op_seq"):
        ops_by_route[r["route_gid"]].append(r)
    unit_cycle = {}
    for mg, rg in route.items():
        unit_cycle[mg] = round(sum(_f(op["cycle_time"]) for op in ops_by_route.get(rg, [])), 4)
    cal = {_parse_day(r["cal_date"]) for r in con.execute("SELECT cal_date FROM calendar WHERE status=0")}
    cal_min, cal_max = (min(cal), max(cal)) if cal else (None, None)
    prefixes = tuple(params.get("purchase_prefix") or ("01", "04"))
    expand_purchase = params.get("expand_purchase", True)
    sub_max = int(params.get("sub_lead_max", 60))

    def available(code):
        m = mat.get(code)
        return max(stock.get(m["gid"], 0.0) - _f(m["safe_qty"]), 0.0) if m else 0.0

    def lead(code):
        return _f(mat[code]["lead_days"]) if code in mat else 0.0

    def sub_lead(code):
        """子件逐层减提前期：material.sub_lead_seconds（UDA1N 秒）÷86400=天，空值 0。
        用户 2026-11-27 口径：不再用 UDA3（备注文本，抠数字成 810 再封顶 60 天）。"""
        m = mat.get(code)
        if not m:
            return 0.0
        return max(0.0, _f(m.get("sub_lead_seconds", 0.0)) / 86400.0)

    def purchase(code):
        return str(code or "").startswith(prefixes)

    def is_workday(day):
        if cal_min and cal_min <= day <= cal_max:
            return day in cal
        return day.weekday() < 5

    def prev_workday(day):
        d = day
        for _ in range(60):
            if is_workday(d):
                return d
            d -= dt.timedelta(days=1)
        return d

    # 逐行：每条需求一条明细，不合并（与 engine 一致）
    # 阶段101：与 engine 同口径——净需求=订单未完数量(qty)，不再减 FHNUM
    sql = "SELECT * FROM demand WHERE qty>0"
    args = []
    if mid:
        sql += " AND mid=?"; args.append(mid)
    sql += " ORDER BY extract_date,inv_code,row_no"
    demand_rows = list(con.execute(sql, args))
    demand_groups = len(demand_rows)
    max_level = int(params.get("max_level", 10))

    # 标准 MRP 低层码：同物料全部需求按交期排序扣库（与 engine 同口径，独立推导）
    tops = []
    for d in demand_rows:
        # 与 engine 同口径：pickup=取货日−固定天数；arrival=交货日期−运输入库提前期。
        # UDA1 在 plan_start 再减，避免重复扣减。
        if date_field == "arrival":
            base = d["due_date"] or d["extract_date"]
            offset = _f(d["trans_days"])
        else:
            base = d["extract_date"] or d["due_date"]
            offset = ahead_days
        # 阶段93：内部用 datetime 流转，due_ts 精确到分钟（0.5 天 = 12 小时真实体现）
        due_dt = dt.datetime.combine(_parse_day(base), dt.time(0, 0)) - dt.timedelta(days=float(offset))
        due = due_dt.date().isoformat()
        # 阶段101：净需求=IQUANTITY−COMPLETE_QTY=qty，不减 shipped
        net_req = _f(d["qty"])
        if net_req <= 0:
            continue
        tops.append({"code": d["inv_code"], "due": due, "due_dt": due_dt, "st": int(_f(d["so_type"], 1)),
                     "qty": net_req, "so": d["so_code"], "parent": "-1", "level": 0,
                     "trans": 0.0})
    llc = {x["code"]: 0 for x in tops}
    for _ in range(max_level):
        changed = False
        for parent, kids in bom.items():
            if parent not in llc:
                continue
            for b in kids:
                want = min(llc[parent] + 1, max_level)
                if llc.get(b["child"], -1) < want:
                    llc[b["child"]] = want
                    changed = True
        if not changed:
            break
    pending = collections.defaultdict(list)
    for x in tops:
        pending[x["code"]].append(x)

    allocated = collections.defaultdict(float)
    expect = []
    for code in sorted(llc, key=lambda c: (llc[c], c)):
        rows = pending.pop(code, [])
        if not rows:
            continue
        rows.sort(key=lambda x: (x.get("due_dt") or dt.datetime.min, int(x["level"]),
                                 str(x["so"] or ""), -float(x["qty"])))
        it_code = "外购" if purchase(code) else ("自制" if code in mat and mat[code]["gid"] in route else "采购")
        for x in rows:
            due, q = x["due"], x["qty"]
            due_dt = x.get("due_dt") or dt.datetime.combine(_parse_day(due), dt.time(0, 0))
            avail = max(available(code) - allocated[code], 0.0)
            net = max(q - avail, 0.0)
            allocated[code] += min(q, avail)
            ld = x["trans"] + lead(code)
            # 阶段94：顶层成品计划开工 = 交期 − 未发数量×单件工时（与主算同口径）
            top_days = 0.0
            if top_worktime and int(x["level"]) == 0 and not purchase(code):
                m = mat.get(code)
                us = unit_cycle.get(m["gid"], 0.0) if m else 0.0
                if us > 0:
                    top_days = max(0.0, min(worktime_max_days, q * us / 3600.0 / workday_hours))
            ps_days = top_days if top_days > 0 else float(ld)
            if top_days > 0:
                ld = round(top_days, 4)  # 展示字段与实际引擎一致
            ps = prev_workday((due_dt - dt.timedelta(days=ps_days)).date()).isoformat()
            expect.append({
                "level": x["level"], "inv_code": code, "gross_qty": round(q, 4),
                "stock_qty": round(avail, 4), "net_qty": round(net, 4), "due_date": due,
                "due_ts": due_dt.strftime("%Y-%m-%d %H:%M"),
                "plan_start": ps, "lead_days": round(ld, 4), "source_type": x["st"],
                "item_type": it_code, "so_code": x["so"], "parent_code": x["parent"],
            })
            if net > 0 and x["level"] < max_level and (expand_purchase or it_code != "外购"):
                # 阶段94：纯 BOM 层级倒推，子件交期 = 父件交期 − 物料表参数(UDA3)。
                # 阶段91–93 的包装扣减已撤销（包装计划是另一套逻辑）。
                for b in bom.get(code, []):
                    child = b["child"]
                    child_due_dt = due_dt - dt.timedelta(days=sub_lead(child))
                    child_due = child_due_dt.date().isoformat()
                    pending[child].append({
                        "code": child, "due": child_due, "due_dt": child_due_dt, "st": x["st"],
                        "qty": net * _f(b["qty"], 1.0), "so": x["so"],
                        "parent": code, "level": x["level"] + 1, "trans": 0.0,
                    })

    actual = [dict(r) for r in con.execute("SELECT * FROM mrp_detail WHERE run_id=?", (run_id,))]
    # 阶段93：与主算 details 同口径按完整交期时刻全局排序，保证同日不同时刻行 zip 对齐
    order = lambda r: (str(r.get("due_ts") or ""), int(r["level"]),
                       str(r["inv_code"] or ""), str(r["so_code"] or ""))
    expect.sort(key=order)
    actual.sort(key=order)

    def keyof(r):
        # 阶段93：due_ts 入 key，同日不同时刻独立成组，避免小时精度被日期维度掩盖
        return (r["level"], r["inv_code"], r["due_date"], r.get("due_ts") or "", r["source_type"])

    ae, aa = collections.defaultdict(list), collections.defaultdict(list)
    for r in expect: ae[keyof(r)].append(r)
    for r in actual: aa[keyof(r)].append(r)
    mismatches = []
    if len(expect) != len(actual):
        mismatches.append({"kind": "行数不同", "expect": len(expect), "actual": len(actual)})
    for k in set(ae) | set(aa):
        le, la = ae.get(k, []), aa.get(k, [])
        if len(le) != len(la):
            mismatches.append({"kind": "组行数不同", "key": str(k), "expect": len(le), "actual": len(la)})
            continue
        for e, a in zip(le, la):
            for fld in FIELDS:
                if e[fld] != a[fld]:
                    mismatches.append({"kind": fld, "key": str(k), "expect": e[fld], "actual": a[fld]})

    return {
        "ok": not mismatches,
        "run_id": run_id,
        "mid": mid,
        "demand_groups": demand_groups,
        "expect_lines": len(expect),
        "actual_lines": len(actual),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:20],
        "message": "完全一致：独立复算 %d 行与落库结果逐字段相同" % len(expect)
                   if not mismatches else "发现 %d 处不一致" % len(mismatches),
    }
