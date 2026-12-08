"""MES Oracle 只读查询小工具（自动排产项目调研用）。

用法:
  python tools/oracle_query.py "SELECT ... FROM ..."
  python tools/oracle_query.py --file sql.sql
默认连 192.168.0.28:1521/ORCL  XYDS/XYDS，可用环境变量覆盖。
仅允许 SELECT / WITH 开头的语句，防止误写生产库。
"""
import argparse
import os
import sys

import oracledb


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sql", nargs="?", help="SQL 语句")
    ap.add_argument("--file", help="从文件读取 SQL")
    ap.add_argument("--host", default=os.getenv("MES_ORACLE_HOST", "192.168.0.28"))
    ap.add_argument("--port", type=int, default=int(os.getenv("MES_ORACLE_PORT", "1521")))
    ap.add_argument("--service", default=os.getenv("MES_ORACLE_SERVICE", "ORCL"))
    ap.add_argument("--user", default=os.getenv("MES_ORACLE_USER", ""))
    ap.add_argument("--password", default=os.getenv("MES_ORACLE_PASS", ""))
    ap.add_argument("--limit", type=int, default=200, help="最多输出行数，0=不限")
    args = ap.parse_args()

    sql = args.sql or (open(args.file, encoding="utf-8").read() if args.file else "")
    sql = sql.strip().rstrip(";")
    if not sql:
        ap.error("需要提供 SQL")
    if not sql.upper().startswith(("SELECT", "WITH")):
        sys.exit("安全限制：只允许 SELECT / WITH 查询")

    dsn = f"(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST={args.host})(PORT={args.port}))(CONNECT_DATA=(SERVICE_NAME={args.service})))"
    con = oracledb.connect(user=args.user, password=args.password, dsn=dsn)
    try:
        cur = con.cursor()
        cur.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(args.limit) if args.limit else cur.fetchall()
        print("\t".join(cols))
        for row in rows:
            print("\t".join("NULL" if v is None else str(v).replace("\t", " ") for v in row))
        print(f"-- rows: {len(rows)}" + (" (truncated)" if args.limit and len(rows) == args.limit else ""))
    finally:
        con.close()


if __name__ == "__main__":
    main()
