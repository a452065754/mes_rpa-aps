#!/usr/bin/env python
"""独立复算 MRP 并与落库结果对账（命令行版）。

用法：
    python tools/audit_mrp.py                # 校验最新一次 MRP
    python tools/audit_mrp.py --run MRPxxx   # 校验指定批次
校验逻辑与页面【校验计算】按钮共用 app/audit.py。
"""
import argparse
import sqlite3
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.audit import audit_run

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "plan.db")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default="", help="MRP run_id，留空取最新")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    if args.run:
        rid = args.run
    else:
        rid = con.execute("SELECT run_id FROM mrp_run ORDER BY created_at DESC LIMIT 1").fetchone()
        if not rid:
            raise SystemExit("没有 MRP 结果，请先运行 MRP")
        rid = rid[0]

    d = audit_run(con, rid)
    print(f"MRP={d.get('run_id')}  MID={d.get('mid')}  顶层需求组={d.get('demand_groups')}")
    print(f"独立复算 {d.get('expect_lines')} 行  vs  实际落库 {d.get('actual_lines')} 行")
    if d.get("ok"):
        print("结论：逐行逐字段完全一致 ✓ （计算过程与落库结果自洽）")
    else:
        print(d.get("message"))
        for b in d.get("mismatches", []):
            print("  ", b)


if __name__ == "__main__":
    main()
