"""按正式版 type=cq 口径提取需求批次（SO_MRP + 最新预示），只写自有库，绝不写 MES。

日期范围口径可用 date_field 切换（默认 pickup=取货日期/发货出厂 DGETDATE；arrival=到货日期/到达客户 DARRIVEDATE）：
  正式订单: SELECT * FROM SO_MRP WHERE ISTATUS=0 AND ISDEL=0 AND QTY>0
            AND <日期字段>>=? AND <日期字段><<? ORDER BY <日期字段>
  最新预示: SO_PRESOMAIN 按 CMAKER 分组取 MAX(DDATE) 的 GID，
            明细 SO_PRESODETAILS 同样按所选日期字段过滤，且排除 CMEMO 非空行
            （正式版界面「备注填 1 = 不参与运算」，正式批次内 CMEMO 全为空）
  批次: MID=GUID, CCODE='MRP'+yyyyMMddHHmmss，SOTYPE=1 正式 / 2 预示
"""
import datetime
import uuid

from app import autosync, config, mapping, ora, store


def _d(v):
    """Oracle DATE 可能是 datetime 或字符串，统一成 YYYY-MM-DD。"""
    s = str(v or "")
    return s[:10]


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _escape(v):
    return str(v or "").replace("'", "''")


# 提取范围可选日期口径：pickup=取货日期(发货出厂)，arrival=到货日期(到达客户)。
# row_idx 对应下方 rows 元组中 DGETDATE / DARRIVEDATE 的位置，用于摘要的实际日期范围。
_DATE_FIELDS = {
    "pickup": {"col": "DGETDATE", "label": "取货日期(发货出厂)", "row_idx": 10},
    "arrival": {"col": "DARRIVEDATE", "label": "到货日期(到达客户)", "row_idx": 8},
}


def _fetch(sql, timeout=240):
    cols, rows = ora.query(sql, timeout=timeout)
    if not cols:
        return []
    return [dict(zip(cols, r)) for r in rows]


# 阶段105：订单完工数量在【提取订单】时实时读 SO_MRP；库存若沿用上次快照，
# 两次取数时点不一致会把完工/出库后的库存算错。提取时一并只读刷新这三张库存表。
STOCK_TABLES = ("stock_balance", "stock_view", "stock_uwm")


def refresh_stock_snapshot(date_from="", date_to=""):
    """提取订单前/后只读刷新库存表，返回 (库存时点, 各表行数, 失败明细)。

    - stock_balance 是 MRP 扣库基准，刷新失败直接中止提取，避免用旧库存算 MRP。
    - stock_view / stock_uwm 仅供对照展示，失败只记录不阻断。
    - 与自动/手动全量同步共用 SYNC_LOCK，避免两个 Java 子进程同时写快照。
    """
    start = str(date_from or "") or "2026-01-01"
    end = str(date_to or "") or "2027-03-02"
    counts, errors = {}, []
    with autosync.SYNC_LOCK:
        qs = mapping.build_queries(start, end)
        with store.tx() as con:
            for table in STOCK_TABLES:
                cols, sql = qs[table]
                try:
                    got_cols, rows = ora.query(sql, timeout=300)
                    if got_cols and len(got_cols) != len(cols):
                        raise RuntimeError("列数不符：" + str(got_cols))
                    if table == "stock_balance" and not rows:
                        raise RuntimeError("库存结存查询返回 0 行，拒绝用空库存覆盖快照")
                    counts[table] = store.replace_snapshot(con, table, cols, rows)
                except Exception as ex:
                    counts[table] = -1
                    errors.append("%s: %s" % (table, ex))
            if counts.get("stock_balance", -1) < 0:
                raise RuntimeError(
                    "库存结存快照刷新失败，已中止提取（避免用旧库存算 MRP）：" + "；".join(errors))
            stock_at = datetime.datetime.now().isoformat(timespec="seconds")
            store.set_meta(con, "stock_synced_at", stock_at)
            store.set_meta(con, "stock_sync_source", "提取订单时只读刷新")
    return stock_at, counts, errors


def _material_names(con):
    """SO_MRP / SO_PRESODETAILS 的 CINVNAME 常为空；物料名以物料主数据快照为准。"""
    return {r["code"]: r["name"] for r in store.rows(con, "SELECT code,name FROM material")}


def backfill_inv_names():
    """给历史提取批次补物料名称（只改自有库 demand，不碰 MES）。"""
    with store.tx() as con:
        names = _material_names(con)
        blanks = store.rows(
            con, "SELECT gid,inv_code FROM demand WHERE inv_name IS NULL OR TRIM(inv_name)=''")
        upd = [(names.get(str(r["inv_code"] or ""), ""), r["gid"]) for r in blanks]
        if upd:
            con.executemany("UPDATE demand SET inv_name=? WHERE gid=?", upd)
    return len(upd)


def _trans_days(subquery):
    """运输+入库提前期：与 mapping.json demand.trans_days 同口径（参数化字段见 mapping）。"""
    return (
        "NVL((SELECT MAX(S1.ISENDDELDAY) FROM HP_DESTINATION S1 "
        "LEFT JOIN PMBB_CUSTOMER S2 ON S1.CCUSTOMERCODE=S2.GID "
        f"WHERE S1.CADDNAME={subquery}.SXDNAME AND S2.CODE={subquery}.CCUSCODE),0)"
        "+NVL((SELECT MAX(S1.IINDELDAY) FROM HP_DESTINATION S1 "
        "LEFT JOIN PMBB_CUSTOMER S2 ON S1.CCUSTOMERCODE=S2.GID "
        f"WHERE S1.CADDNAME={subquery}.SXDNAME AND S2.CODE={subquery}.CCUSCODE),0)"
    )


def extract(date_from, date_to, note="", ccode="", date_field="pickup"):
    """从 MES 只读取数生成需求批次，返回摘要。
    ccode 非空时按正式需求批次（S0_MRP_SODETAILS.CCODE）原样提取，便于与正式版逐行对账。
    date_field=pickup（默认）按取货日 DGETDATE 过滤；arrival 按到货日 DARRIVEDATE 过滤。
    """
    ccode = str(ccode or "").strip()
    date_field = str(date_field or "pickup").strip().lower()
    if date_field not in _DATE_FIELDS:
        raise ValueError("日期口径只支持 pickup（取货日期）或 arrival（到货日期）")
    df = _DATE_FIELDS[date_field]
    date_col, date_label = df["col"], df["label"]
    if not ccode:
        if not date_from or not date_to:
            raise ValueError(f"必须选择{date_label}开始与结束日期")
        if date_from > date_to:
            raise ValueError(f"{date_label}开始日期不能晚于结束日期")
    d1 = _escape(date_from)
    d2 = _escape(date_to)
    # 阶段99：预示只是参考，过当天即失效；订单可能延期交付需保留设定范围内全部日期。
    # 预示下界 = max(设定起始日, 提取当天)；当天取本机日期，与 MES 服务器无关。
    today = datetime.date.today().isoformat()
    fc_from = max(str(date_from or ""), today) if (date_from and date_to) else str(date_from or "")
    dfc1 = _escape(fc_from)

    # 正式需求批次原样提取：直接读正式版落库的需求快照，行数/物料/日期与正式 MRP 完全一致
    if ccode:
        sql_ccode = f"""
SELECT GID, MID, CCODE, IROWNO, IFXNUMBER, CINVCODE, CINVSTD, CINVNAME,
       CCUSCODE, CCUSNAME, SXDNAME, DARRIVEDATE, DGETDATE,
       IQUANTITY AS QTY, IFHQUANTITY, FHNUM, SOTYPE, CREATEUSER AS IMPORTER,
       IQUANTITY AS ORDER_QTY, CAST(NULL AS NUMBER) AS DONE_QTY,
       {_trans_days('T')} AS TRANS_DAYS
FROM S0_MRP_SODETAILS T
WHERE CCODE='{_escape(ccode)}'
ORDER BY SOTYPE, {date_col}, CINVCODE
"""
        data = _fetch(sql_ccode)
        if not data:
            raise ValueError(f"正式需求批次 {ccode} 未找到数据")
        sources = [("batch", data)]
    else:
        sources = None  # 下面按日期范围分别取订单与最新预示

    # 正式订单：SO_MRP 视图（qty = IQUANTITY - COMPLETE_QTY），口径与正式版一致
    sql_order = f"""
SELECT GID, MID, CCODE, IROWNO, IFXNUMBER, CINVCODE, CINVSTD, CINVNAME,
       CCUSCODE, CCUSNAME, SXDNAME, DARRIVEDATE, DGETDATE,
       QTY, IFHQUANTITY, FHNUM, ISTATUS, ISDEL, SOTYPE,
       IQUANTITY AS ORDER_QTY, YBGSL AS DONE_QTY, CREATEUSER AS IMPORTER,
       {_trans_days('T')} AS TRANS_DAYS
FROM SO_MRP T
WHERE ISTATUS=0 AND ISDEL=0 AND QTY>0
  AND {date_col}>=TO_DATE('{d1}','YYYY-MM-DD')
  AND {date_col}<TO_DATE('{d2}','YYYY-MM-DD')+1
ORDER BY {date_col}
"""
    # 最新预示：每个 CMAKER 取 DDATE 最新的一批主表，明细按同一日期口径范围
    sql_forecast = f"""
SELECT D.GID, D.MID, D.CCODE, D.IROWNO, D.IFXNUMBER, D.CINVCODE, D.CINVSTD, D.CINVNAME,
       D.CCUSCODE, D.SXDNAME, D.DARRIVEDATE, D.DGETDATE, P.CMAKER AS IMPORTER,
       D.IQUANTITY AS QTY, D.IFHQUANTITY,
       D.IQUANTITY AS ORDER_QTY, CAST(NULL AS NUMBER) AS DONE_QTY,
       CAST(NULL AS NUMBER) AS FHNUM, D.ISTATUS, D.ISDEL,
       CAST(2 AS NUMBER) AS SOTYPE,
       {_trans_days('D')} AS TRANS_DAYS
FROM SO_PRESODETAILS D
LEFT JOIN SO_PRESOMAIN P ON P.GID=D.MID
WHERE D.MID IN (
  SELECT GID FROM SO_PRESOMAIN
  WHERE DDATE IN (SELECT MAX(DDATE) FROM SO_PRESOMAIN GROUP BY CMAKER)
)
  AND D.{date_col}>=TO_DATE('{dfc1}','YYYY-MM-DD')
  AND D.{date_col}<TO_DATE('{d2}','YYYY-MM-DD')+1
  AND TRIM(D.CMEMO) IS NULL
ORDER BY D.{date_col}
"""

    if sources is None:
        orders = _fetch(sql_order)
        forecasts = _fetch(sql_forecast)
        sources = [("order", orders), ("forecast", forecasts)]
    # 阶段105：订单/完工数量已读完，立刻只读刷新库存快照——两边取数时点只差几秒，
    # 避免「订单按新完工量算、库存还是旧快照」导致 MRP 可用库存与台账对不上。
    stock_at, stock_counts, stock_errors = refresh_stock_snapshot(date_from, date_to)
    with store.tx() as con:
        mat_names = _material_names(con)

    mid = str(uuid.uuid4())
    batch = "MRP" + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    created = datetime.datetime.now().isoformat(timespec="seconds")
    rows = []
    for src, data in sources:
        for r in data:
            st = _num(r.get("SOTYPE"), 1 if src == "order" else 2)
            real_src = src if src in ("order", "forecast") else ("order" if st == 1 else "forecast")
            rows.append((
                str(r.get("GID") or uuid.uuid4()), mid, batch,
                str(r.get("IFXNUMBER") or ""), _num(r.get("IROWNO")),
                str(r.get("CINVCODE") or ""), _num(r.get("QTY")),
                _num(r.get("FHNUM") if _num(r.get("FHNUM")) else r.get("IFHQUANTITY")),
                _d(r.get("DARRIVEDATE")), st,
                _d(r.get("DGETDATE")), _num(r.get("TRANS_DAYS")),
                str(r.get("CINVNAME") or mat_names.get(str(r.get("CINVCODE") or ""), "")),
                str(r.get("CCUSNAME") or ""),
                str(r.get("CCUSCODE") or ""), real_src,
                _num(r.get("ORDER_QTY")), _num(r.get("DONE_QTY")),
                str(r.get("IMPORTER") or ""),
                str(r.get("SXDNAME") or ""),
            ))
    # 阶段101：提取摘要净需求=订单未完数量(qty)，不再减 shipped(FHNUM 只展示)
    net = sum(max(0.0, q) for q in (x[6] for x in rows))
    n_order = sum(1 for x in rows if x[15] == "order")
    n_forecast = len(rows) - n_order
    days = [x[df["row_idx"]] for x in rows if x[df["row_idx"]]]
    actual_from = min(days) if days else date_from
    actual_to = max(days) if days else date_to
    # 设定范围（用户选的）与实际数据范围分开记录；列表两个都显示，不再互相冒充。
    req_from = str(date_from or "")
    req_to = str(date_to or "")
    if ccode:
        req_from, req_to = actual_from or "", actual_to or ""
    fc_note = ("" if ccode or not (date_from and date_to) else
               f"；预示仅取 {fc_from} 起（当天之前的预示已失效不取）")
    stock_note = (f"；库存快照随提取刷新 {stock_at}"
                  f"（结存 {stock_counts.get('stock_balance', 0)} 行）")
    if stock_errors:
        stock_note += "（对照表失败：" + "；".join(stock_errors) + "）"
    summary = {
        "mid": mid, "batch": batch, "created_at": created,
        "date_from": actual_from, "date_to": actual_to,
        "req_date_from": req_from, "req_date_to": req_to,
        "forecast_from": fc_from if not ccode else "",
        "date_field": date_field, "date_label": date_label, "date_column": date_col,
        "order_lines": n_order, "forecast_lines": n_forecast,
        "total_lines": len(rows), "net_qty": round(net, 2),
        "source": "MES只读",
        "stock_at": stock_at, "stock_counts": stock_counts, "stock_errors": stock_errors,
        "note": (f"正式需求批次 {ccode}（S0_MRP_SODETAILS 只读快照原样提取）；"
                 f"日期口径={date_label}({date_col})" if ccode else
                 (note or f"SO_MRP + 最新预示（SO_PRESOMAIN 按 CMAKER 取 MAX(DDATE)，排除 CMEMO 非空行），"
                          f"按{date_label}({date_col})范围提取")) + fc_note + stock_note,
    }
    with store.tx() as con:
        con.execute(
            "INSERT INTO demand_batch (mid,batch,created_at,date_from,date_to,req_date_from,req_date_to,date_field,"
            "order_lines,forecast_lines,total_lines,net_qty,source,note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, batch, created, actual_from, actual_to, req_from, req_to, date_field,
             n_order, n_forecast, len(rows), round(net, 2), "MES只读", summary["note"]),
        )
        con.executemany(
            "INSERT INTO demand (gid,mid,batch,so_code,row_no,inv_code,qty,shipped,due_date,"
            "so_type,extract_date,trans_days,inv_name,cus_name,cus_code,src,order_qty,done_qty,importer,sxd_name) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows,
        )
        store.set_meta(con, "last_extract_batch", batch)
    return summary


def delete_batch(mid):
    with store.tx() as con:
        d = con.execute("DELETE FROM demand WHERE mid=?", (mid,)).rowcount
        con.execute("DELETE FROM demand_batch WHERE mid=?", (mid,))
    return d
