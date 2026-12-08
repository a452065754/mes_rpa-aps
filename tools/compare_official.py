#!/usr/bin/env python
"""与正式服 MRP 结果对账（正式库全程只读，写操作只落自有 SQLite）。

流程：
  1. 连正式库（环境变量 MES_ORACLE_HOST 指向 .26）读 HP_MRP_PPCMAIN，找正式计算批次：
     GID=结果批次MID，CCODE=需求批次MID。
  2. 只读取数，把正式库快照同步到自有库（demand/bom/material/stock_view 等）。
  3. 用同一需求批次 CCODE 跑我方 MRP（引擎重算）。
  4. 读正式结果 HP_MRP_PPCDETAILS_DAY（按结果批次 GID）。
  5. 按 (物料, 交期日, 层级) 聚合双方净需求，导出差异 CSV + 汇总。

用法：
  MES_ORACLE_HOST=192.168.0.26 python tools/compare_official.py --gid a40b9edc21f34dea841bf2577ab2a3fc
  MES_ORACLE_HOST=192.168.0.26 python tools/compare_official.py            # 默认取最新正式批次
"""
import argparse
import collections
import csv
import datetime as dt
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from app import config, store, ora, mapping, engine  # noqa: E402

OUT_DIR = os.path.join(BASE, "data", "compare")


def day(s):
    """从各种日期字符串取 YYYY-MM-DD。"""
    if not s:
        return ""
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return s[:10]


def find_official_run(gid=""):
    """从正式主表找计算批次：GID=结果批次，CCODE=需求批次。"""
    if gid:
        sql = ("SELECT GID,CCODE,TO_CHAR(CJSJ,'YYYY-MM-DD') CJSJ FROM HP_MRP_PPCMAIN "
               f"WHERE GID='{gid}'")
    else:
        sql = ("SELECT * FROM (SELECT GID,CCODE,TO_CHAR(CJSJ,'YYYY-MM-DD') CJSJ "
               "FROM HP_MRP_PPCMAIN ORDER BY CJSJ DESC) WHERE ROWNUM=1")
    cols, rows = ora.query(sql)
    if not rows:
        raise SystemExit("正式主表未找到计算批次")
    return dict(zip(cols, rows[0]))


def official_results(gid):
    """读正式结果明细，按 (物料,交期,层级) 聚合净需求/毛需求。"""
    sql = ("SELECT CINVCODE,DARRIVEDATE,ILEVEL,IQTY,NETQTY,SOTYPE,CPARINVCODE "
           f"FROM HP_MRP_PPCDETAILS_DAY WHERE MID='{gid}'")
    cols, rows = ora.query(sql)
    agg = collections.defaultdict(lambda: {"gross": 0.0, "net": 0.0, "cnt": 0})
    for r in rows:
        d = dict(zip(cols, r))
        k = (str(d["CINVCODE"] or "").strip(), day(d["DARRIVEDATE"]), int(d["ILEVEL"] or 0))
        agg[k]["gross"] += float(d["IQTY"] or 0)
        agg[k]["net"] += float(d["NETQTY"] or 0)
        agg[k]["cnt"] += 1
    return agg, len(rows)


def demand_cols_sql(mid):
    """按 mapping 的 demand 字段映射，生成只取目标需求批次的只读 SQL。"""
    spec = mapping.load()["tables"]["demand"]
    selects = []
    for alias, it in spec["fields"].items():
        field = (it.get("field") or "").strip()
        expr = (it.get("expr") or "").strip()
        const = it.get("const")
        tf = (it.get("transform") or "").strip()
        col = expr or field or ("'" + str(const) + "'" if const is not None else "NULL")
        if tf == "NVL0":
            col = f"NVL({col},0)"
        elif tf == "DATE":
            col = f"TO_CHAR({col},'YYYY-MM-DD')"
        selects.append(f"{col} AS {alias}")
    sql = "SELECT " + ",".join(selects) + " FROM " + spec["source_table"]
    sql += f" WHERE MID='{mid}'"
    return selects, [a for a in spec["fields"]], sql


def sync_target_demand(mid):
    """只按目标 mid 补取需求，绕开快照 60000 行截断。"""
    selects, cols, sql = demand_cols_sql(mid)
    print("[sync] demand(target mid) ... ", end="", flush=True)
    got_cols, rows = ora.query(sql)
    if got_cols and len(got_cols) != len(cols):
        raise SystemExit(f"demand 列数不符 {len(got_cols)} vs {len(cols)}")
    with store.tx() as con:
        con.execute("DELETE FROM demand")
        n = store.replace_snapshot(con, "demand", cols, rows)
    print(n, "rows")
    return n


def sync_snapshot(start, end):
    """只读取数：把正式库快照同步到自有库（覆盖 demand 等表）。"""
    store.init_db()
    qs = mapping.build_queries(start, end)
    with store.tx() as con:
        for table, (cols, sql) in qs.items():
            print(f"[sync] {table} ... ", end="", flush=True)
            try:
                got_cols, rows = ora.query(sql)
                if got_cols and len(got_cols) != len(cols):
                    print("SKIP 列数不符", got_cols); continue
                n = store.replace_snapshot(con, table, cols, rows)
                print(n, "rows")
            except Exception as ex:
                print("FAILED:", ex)
        store.set_meta(con, "snapshot_at", dt.datetime.now().isoformat(timespec="seconds"))
        store.set_meta(con, "demand_range", f"{start}~{end}")


def our_results(mid, start, end):
    """用正式需求批次跑我方 MRP，按 (物料,交期,层级) 聚合。"""
    with store.tx() as con:
        rid, demands, details, issues, used_mid = engine.Planner(con).run_mrp(
            limit=0, mid=mid, date_from=start, date_to=end)
        rows = store.rows(con, "SELECT inv_code,due_date,level,gross_qty,net_qty,item_type,so_code "
                               "FROM mrp_detail WHERE run_id=?", (rid,))
    agg = collections.defaultdict(lambda: {"gross": 0.0, "net": 0.0, "cnt": 0})
    for r in rows:
        k = (str(r["inv_code"] or "").strip(), day(r["due_date"]), int(r["level"] or 0))
        agg[k]["gross"] += float(r["gross_qty"] or 0)
        agg[k]["net"] += float(r["net_qty"] or 0)
        agg[k]["cnt"] += 1
    return rid, agg, len(rows), demands, issues


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gid", default="", help="正式结果批次MID(GID)，留空取最新")
    ap.add_argument("--start", default="2026-10-01", help="快照取数起（覆盖需求批次取货范围）")
    ap.add_argument("--end", default="2026-12-31", help="快照取数止")
    ap.add_argument("--no-sync", action="store_true", help="跳过重新同步快照（已同步时用）")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    print("正式库:", config.MES_HOST, "服务:", config.MES_SERVICE, "用户:", config.MES_USER)

    off = find_official_run(args.gid)
    gid, demand_mid = off["GID"], off["CCODE"]
    print(f"正式批次 GID={gid}  计算日={off['CJSJ']}  需求批次 CCODE={demand_mid}")

    if not args.no_sync:
        sync_snapshot(args.start, args.end)
    # 快照 60000 行会截断，目标批次可能不在其中；按 mid 精确补取 demand
    n = sync_target_demand(demand_mid)
    print(f"目标需求批次 {demand_mid[:8]} 补取 {n} 行")

    off_agg, off_rows = official_results(gid)
    rid, our_agg, our_rows, demands, issues = our_results(demand_mid, "", "")
    print(f"正式结果 {off_rows} 行 -> {len(off_agg)} 组；我方 {our_rows} 行 -> {len(our_agg)} 组 "
          f"(MRP={rid}, 需求{demands}行, 异常{issues})")

    keys = sorted(set(off_agg) | set(our_agg))
    rows = []
    for k in keys:
        o = off_agg.get(k, {"gross": 0, "net": 0, "cnt": 0})
        a = our_agg.get(k, {"gross": 0, "net": 0, "cnt": 0})
        dnet = round(a["net"] - o["net"], 3)
        dgross = round(a["gross"] - o["gross"], 3)
        rows.append({
            "物料": k[0], "交期": k[1], "层级": k[2],
            "正式毛需求": o["gross"], "我方毛需求": a["gross"], "毛差": dgross,
            "正式净需求": o["net"], "我方净需求": a["net"], "净差": dnet,
            "正式行数": o["cnt"], "我方行数": a["cnt"],
            "状态": ("两边一致" if o["net"] == a["net"] and o["gross"] == a["gross"]
                     else ("仅正式有" if a["cnt"] == 0 else ("仅我方有" if o["cnt"] == 0 else "数量差异"))),
        })

    total_off_net = sum(v["net"] for v in off_agg.values())
    total_our_net = sum(v["net"] for v in our_agg.values())
    same = sum(1 for r in rows if r["状态"] == "两边一致")
    print(f"\n=== 汇总 ===")
    print(f"组合计 {len(rows)}；一致 {same} ({same/len(rows)*100:.1f}%)；差异 {len(rows)-same}")
    print(f"正式净需求总量 {total_off_net:.0f}；我方 {total_our_net:.0f}；差 {total_our_net-total_off_net:.0f} "
          f"({(total_our_net-total_off_net)/total_off_net*100:.1f}%)" if total_off_net else "")
    st = collections.Counter(r["状态"] for r in rows)
    print("状态分布:", dict(st))

    # 第二视角：忽略交期，只按 物料+层级 聚合 —— 剥离"子件交期继承"差异后的净需求吻合度
    by_mat_o = collections.defaultdict(float)
    by_mat_a = collections.defaultdict(float)
    for k, v in off_agg.items():
        by_mat_o[(k[0], k[2])] += v["net"]
    for k, v in our_agg.items():
        by_mat_a[(k[0], k[2])] += v["net"]
    mkeys = set(by_mat_o) | set(by_mat_a)
    msame = sum(1 for k in mkeys if abs(by_mat_o[k] - by_mat_a[k]) < 0.01)
    print(f"忽略交期(物料+层级): {len(mkeys)} 组, 一致 {msame} ({msame/len(mkeys)*100:.1f}%) "
          "— 剥离子件交期差异后的净需求吻合度")
    print("注：交期差 +2 天最多 = 正式版子件逐层减提前期、我方继承父交期所致")

    csv_path = os.path.join(OUT_DIR, f"diff_{gid[:8]}.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)
    meta = {"official_gid": gid, "demand_mid": demand_mid, "official_rows": off_rows,
            "our_run": rid, "our_rows": our_rows, "groups": len(rows), "same": same,
            "diff": len(rows) - same, "status": dict(st),
            "total_off_net": total_off_net, "total_our_net": total_our_net,
            "note": "口径差异：我方合并计算/子件交期继承/库存统一MES/左右件未合拢"}
    with open(os.path.join(OUT_DIR, f"summary_{gid[:8]}.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print("差异明细:", csv_path)


if __name__ == "__main__":
    main()
