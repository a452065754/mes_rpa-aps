"""从 MES Oracle 只读导出快照到独立 SQLite（不改 MES 任何表）。

表名字段名全部来自 config/mapping.json —— 改字段无需改本源码。
用法: python tools/export_mes.py [--start 2026-01-01] [--end 2026-03-01] [--only demand,bom]
底层走 JDK8 + ojdbc6 的 tools/OraQuery.java（python thin 驱动连不上这台 11g）。
"""
import argparse
import datetime
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from app import config, store, ora, mapping  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-01-01")
    ap.add_argument("--end", default="2026-03-01")
    ap.add_argument("--only", help="只导出指定表，逗号分隔")
    args = ap.parse_args()

    store.init_db()
    qs = mapping.build_queries(args.start, args.end)
    only = set(args.only.split(",")) if args.only else None
    source = f"{config.MES_HOST}:{config.MES_PORT}/{config.MES_SERVICE}@{config.MES_USER}"
    print(f"[export] 数据源 {source}（只读）")
    with store.tx() as con:
        for table, (cols, sql) in qs.items():
            if only and table not in only:
                continue
            print(f"[export] {table} ... ", end="", flush=True)
            try:
                got_cols, rows = ora.query(sql)
                if got_cols and len(got_cols) != len(cols):
                    print(f"SKIP 列数不符 {got_cols}")
                    continue
                n = store.replace_snapshot(con, table, cols, rows)
                print(f"{n} rows")
            except Exception as ex:
                print(f"FAILED: {ex}")
        now = datetime.datetime.now().isoformat(timespec="seconds")
        store.set_meta(con, "snapshot_at", now)
        # 阶段105：全量同步同样刷新了库存表，统一维护库存时点，页面提示取数一致性
        store.set_meta(con, "stock_synced_at", now)
        store.set_meta(con, "stock_sync_source", "全量快照同步")
        store.set_meta(con, "snapshot_mes", f"{config.MES_HOST}:{config.MES_PORT}/{config.MES_SERVICE}")
        store.set_meta(con, "demand_range", f"{args.start}~{args.end}")
        store.set_meta(con, "mapping_at", mapping.load().get("updated_at", ""))
    print("导出完成 ->", config.DB_PATH)


if __name__ == "__main__":
    main()
