"""考勤库只读快照同步（阶段 58）。

从考勤系统 SQL Server（192.168.0.250/security_db）**只读**同步班次/时段/休息段/
人员/部门/班组/排班到本地 data/plan.db。考勤库全程 SELECT，写操作只落本地库。

本机无 pyodbc/pymssql/sqlcmd，用系统内置 .NET SqlClient（PowerShell）查询，
输出 TSV（UTF-8）后由本脚本解析入库；中文不会乱码。

用法：
  python tools/export_attendance.py                 # 同步全部
  python tools/export_attendance.py --only shift    # 只同步班次相关（shift/timeslot/break）
  python tools/export_attendance.py --host ... --db ... --user ... --pass ...
连接参数默认取自 config/attendance.json（页面/手动可改），环境变量可覆盖。
"""
import argparse
import json
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
from app import store, config  # noqa: E402

CFG_FILE = os.path.join(BASE, "config", "attendance.json")
DEFAULTS = {
    "host": "127.0.0.1", "db": "security_db", "user": "<账号>", "password": "<密码>",
    "note": "考勤库只读账号；只同步到本地 plan.db，不写考勤库。",
}

# 每张表：(目标表, SQL)。列顺序与 store.SCHEMA 中一致。
QUERIES = {
    "shift": [
        ("att_shift", "SELECT id,shift_no,shift_name,0 FROM att_shift"),
        ("att_timeslot", "SELECT id,period_name,to_work_time,off_work_time,working_hours FROM att_timeslot"),
        ("att_break_time", "SELECT id,name,start_time,end_time FROM att_break_time"),
        ("att_shift_slot", "SELECT shift_id,timeslot_id FROM att_shift_timeslot"),
        ("att_slot_break", "SELECT timeslot_id,breaktime_id FROM att_timeslot_breaktime"),
    ],
    "person": [
        ("att_person", "SELECT id,pin,name,auth_dept_id,status FROM pers_person"),
        ("att_dept", "SELECT id,code,name,parent_id FROM auth_department"),
        ("att_group", "SELECT id,group_no,group_name FROM att_group"),
    ],
}

ALL_GROUPS = ("shift", "person")


def load_cfg():
    d = dict(DEFAULTS)
    try:
        with open(CFG_FILE, encoding="utf-8") as f:
            d.update(json.load(f))
    except (OSError, ValueError):
        pass
    for k in ("host", "db", "user", "password"):
        env = "ATT_" + k.upper()
        if os.getenv(env):
            d[k] = os.environ[env]
    return d


def ps_query(cfg, sql):
    """用 .NET SqlClient 只读查询，返回行列表（字符串），UTF-8 输出。"""
    cs = ("Server={host};Database={db};User Id={user};Password={pwd};"
          "TrustServerCertificate=True;Connect Timeout=15").format(
              host=cfg["host"], db=cfg["db"], user=cfg["user"], pwd=cfg["password"])
    # PowerShell 脚本：连接 → SELECT → 按 TSV 输出（字段内换行/制表符替换为空格）
    script = r'''
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$cs = 'CS_PLACEHOLDER'
$sql = 'SQL_PLACEHOLDER'
$con = New-Object System.Data.SqlClient.SqlConnection($cs)
try {
  $con.Open()
  $cmd = $con.CreateCommand(); $cmd.CommandText = $sql
  $rd = $cmd.ExecuteReader()
  while ($rd.Read()) {
    $vals = @()
    for ($i=0; $i -lt $rd.FieldCount; $i++) {
      $v = $rd.GetValue($i)
      if ($v -is [DBNull]) { $v = '' }
      if ($v -is [DateTime]) { $v = $v.ToString('yyyy-MM-dd HH:mm:ss') }
      $v = ([string]$v).Replace("`t",' ').Replace("`r",' ').Replace("`n",' ')
      $vals += $v
    }
    [Console]::Out.WriteLine(($vals -join "`t"))
  }
  $rd.Close()
} finally { if ($con.State -eq 'Open') { $con.Close() } }
'''
    script = script.replace("CS_PLACEHOLDER", cs.replace("'", "''"))
    script = script.replace("SQL_PLACEHOLDER", sql.replace("'", "''"))
    # 用 -EncodedCommand 避免引号/中文被 bash 破坏
    import base64
    enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                       capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError("考勤库查询失败: " + r.stderr.decode("utf-8", "replace")[:500])
    out = r.stdout.decode("utf-8", "replace")
    return [ln.split("\t") for ln in out.splitlines() if ln.strip()]


def norm(v):
    return None if v == "" else v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=ALL_GROUPS, help="只同步一组")
    args = ap.parse_args()
    cfg = load_cfg()
    store.init_db()  # 确保考勤表已建
    groups = [args.only] if args.only else ALL_GROUPS
    total = {}
    with store.tx() as con:
        for g in groups:
            for table, sql in QUERIES[g]:
                try:
                    data = ps_query(cfg, sql)
                except Exception as ex:
                    print("[跳过] %s: %s" % (table, ex))
                    continue
                # 规整每行字段数
                width = len(data[0]) if data else 0
                data = [(row + [""] * width)[:width] for row in data]
                con.execute("DELETE FROM " + table)
                if data:
                    ph = ",".join("?" for _ in range(width))
                    con.executemany("INSERT INTO %s VALUES (%s)" % (table, ph),
                                    [tuple(norm(x) for x in row) for row in data])
                total[table] = len(data)
                print("%-16s %6d 行" % (table, len(data)))
        store.set_meta(con, "attendance_synced_at", config.time.strftime("%Y-%m-%d %H:%M:%S"))
        store.set_meta(con, "attendance_source", "%s/%s" % (cfg["host"], cfg["db"]))
    print("完成：", total)


if __name__ == "__main__":
    main()
