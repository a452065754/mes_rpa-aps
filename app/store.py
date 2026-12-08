"""独立结果库（SQLite）。所有表以 aps_ 前缀，与 MES 完全隔离。"""
import os
import sqlite3
import threading
from contextlib import contextmanager

from app import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS demand_batch (
  mid TEXT PRIMARY KEY, batch TEXT, created_at TEXT, date_from TEXT, date_to TEXT,
  req_date_from TEXT DEFAULT '', req_date_to TEXT DEFAULT '',
  date_field TEXT DEFAULT 'pickup',
  order_lines INTEGER DEFAULT 0, forecast_lines INTEGER DEFAULT 0, total_lines INTEGER DEFAULT 0,
  net_qty REAL DEFAULT 0, source TEXT DEFAULT 'MES', note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS demand (
  gid TEXT, mid TEXT, batch TEXT, so_code TEXT, row_no INTEGER,
  inv_code TEXT, qty REAL, shipped REAL, due_date TEXT, so_type INTEGER, extract_date TEXT,
  trans_days REAL DEFAULT 0, inv_name TEXT DEFAULT '', cus_name TEXT DEFAULT '',
  cus_code TEXT DEFAULT '', src TEXT DEFAULT 'order',
  order_qty REAL DEFAULT 0, done_qty REAL DEFAULT 0, importer TEXT DEFAULT '',
  sxd_name TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS bom (gid TEXT, parent TEXT, child TEXT, qty REAL);
CREATE TABLE IF NOT EXISTS material (
  gid TEXT, code TEXT, name TEXT, lead_days REAL, safe_qty REAL, wc_gid TEXT,
  sub_lead_days REAL DEFAULT 0, sub_lead_seconds REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS stock_view (mrl_gid TEXT, qty REAL);
-- 结存口径库存（阶段 81）：最近扎帐期期末 + 扎帐日之后出入库（结存版.sql），MRP 扣库以此为准
CREATE TABLE IF NOT EXISTS stock_balance (mrl_gid TEXT, qty REAL);
CREATE TABLE IF NOT EXISTS stock_uwm (mrl_code TEXT, qty REAL);
CREATE TABLE IF NOT EXISTS route_product (gid TEXT, material_gid TEXT, route_gid TEXT, is_default INTEGER);
CREATE TABLE IF NOT EXISTS route_line (gid TEXT, code TEXT, name TEXT, wc_gid TEXT, lead_time REAL, cycle_time REAL);
CREATE TABLE IF NOT EXISTS route_op (
  gid TEXT, route_gid TEXT, op_seq INTEGER, op_code TEXT, op_name TEXT, cycle_time REAL, prepare_time REAL);
CREATE TABLE IF NOT EXISTS equip_op (gid TEXT, op_gid TEXT, equip_gid TEXT, sph REAL, beat REAL, people REAL);
CREATE TABLE IF NOT EXISTS equipment (gid TEXT, code TEXT, name TEXT, sph REAL, people REAL, beat REAL);
CREATE TABLE IF NOT EXISTS op_cell (gid TEXT, op_gid TEXT, work_cell_gid TEXT, work_center_gid TEXT);
CREATE TABLE IF NOT EXISTS work_cell (gid TEXT, code TEXT, name TEXT, work_center_gid TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS work_center (gid TEXT, code TEXT, name TEXT, calendar_gid TEXT, lead_time REAL,
  location_gid TEXT DEFAULT '', is_outsourcing INTEGER DEFAULT 0, class_flag INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS location (gid TEXT, pid TEXT DEFAULT '', code TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS calendar (cal_date TEXT, status INTEGER);
-- 模具关系 + 模具台账编号/名称（GID 看不懂，页面按编号名称+零件号展示）
CREATE TABLE IF NOT EXISTS mold (inv_gid TEXT, mold_gid TEXT, mold_code TEXT DEFAULT '',
  mold_name TEXT DEFAULT '', ratio REAL);
CREATE TABLE IF NOT EXISTS line_report (
  mrl_code TEXT, op_code TEXT, ccxs REAL DEFAULT 0, weldpoint REAL DEFAULT 0, manning REAL);
CREATE INDEX IF NOT EXISTS idx_line_report_key ON line_report(mrl_code, op_code);
-- 第一步独立包装计划：货流方式(BZFS) + 包装基础工时快照 + 结果表（不进 MRP/APS）
CREATE TABLE IF NOT EXISTS goodsflow (
  inv_code TEXT, cus_code TEXT, sxd_name TEXT, des_gid TEXT, bzfs REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_goodsflow_key ON goodsflow(inv_code, cus_code, des_name);
CREATE TABLE IF NOT EXISTS pack_work (
  des_gid TEXT, inv_code TEXT, sph REAL DEFAULT 0, py REAL DEFAULT 0, created_at TEXT,
  des_name TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_pack_work_key ON pack_work(des_gid, inv_code);
-- 阶段77：物料组（含 ZP 包装装配件），用于判定订单物料的包装子件是本身还是 BOM 子件。
CREATE TABLE IF NOT EXISTS mrl_group (
  group_gid TEXT, group_code TEXT, group_name TEXT, inv_gid TEXT, inv_code TEXT, inv_name TEXT);
CREATE INDEX IF NOT EXISTS idx_mrl_group_code ON mrl_group(group_code, inv_code);
CREATE TABLE IF NOT EXISTS pack_task (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, mid TEXT, batch TEXT, created_at TEXT,
  so_code TEXT, inv_code TEXT, inv_name TEXT, cus_code TEXT, cus_name TEXT, sxd_name TEXT,
  so_type INTEGER DEFAULT 1,
  bzfs REAL DEFAULT -1, flow_des_name TEXT DEFAULT '', pack_type TEXT DEFAULT '',
  pack_mode TEXT DEFAULT '',
  order_qty REAL DEFAULT 0, done_qty REAL DEFAULT 0, pack_qty REAL DEFAULT 0,
  spec_sph REAL DEFAULT 0, spec_py REAL DEFAULT 0,
  beat REAL DEFAULT 0, capacity REAL DEFAULT 0, hours REAL DEFAULT 0,
  resource TEXT DEFAULT '', spec_source TEXT DEFAULT '', note TEXT DEFAULT '',
  due_date TEXT DEFAULT '', latest_finish TEXT DEFAULT '',
  plan_start TEXT DEFAULT '', plan_end TEXT DEFAULT '',
  need_people INTEGER DEFAULT 0, over_cap INTEGER DEFAULT 0, late INTEGER DEFAULT 0,
  pack_child_code TEXT DEFAULT '', pack_child_name TEXT DEFAULT '',
  latest_start TEXT DEFAULT '', late_start INTEGER DEFAULT 0,
  child_stock_qty REAL DEFAULT 0, child_short_qty REAL DEFAULT 0,
  pack_delay INTEGER DEFAULT 0, adjust INTEGER DEFAULT 0, warn TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_pack_task_mid ON pack_task(mid);
CREATE INDEX IF NOT EXISTS idx_pack_task_run ON pack_task(run_id);
CREATE TABLE IF NOT EXISTS pack_run (
  run_id TEXT PRIMARY KEY, created_at TEXT, mid TEXT, batch TEXT, task_count INTEGER, params TEXT);

CREATE TABLE IF NOT EXISTS mrp_run (
  run_id TEXT PRIMARY KEY, created_at TEXT, params TEXT, status TEXT, demand_count INTEGER, detail_count INTEGER);
CREATE TABLE IF NOT EXISTS mrp_detail (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, so_code TEXT, parent_code TEXT, inv_code TEXT,
  level INTEGER, gross_qty REAL, stock_qty REAL, net_qty REAL, due_date TEXT, plan_start TEXT,
  lead_days REAL, route_gid TEXT, source_type INTEGER, item_type TEXT, importer TEXT DEFAULT '',
  due_ts TEXT DEFAULT '', order_due_date TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS aps_run (
  run_id TEXT PRIMARY KEY, created_at TEXT, mrp_run_id TEXT, params TEXT, status TEXT, task_count INTEGER);
CREATE TABLE IF NOT EXISTS aps_task (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, mrp_run_id TEXT, so_code TEXT, inv_code TEXT,
  op_seq INTEGER, op_code TEXT, op_name TEXT, equip_code TEXT, equip_name TEXT, work_cell TEXT,
  inv_name TEXT DEFAULT '', area_name TEXT DEFAULT '', work_center_name TEXT DEFAULT '',
  so_type INTEGER DEFAULT 1,
  qty REAL, sph REAL, beat REAL, people REAL, load_hours REAL,
  punch REAL DEFAULT 0, weldpoint REAL DEFAULT 0, manning REAL DEFAULT 0,
  plan_start TEXT, plan_end TEXT, due_date TEXT, status TEXT, warning TEXT);
CREATE TABLE IF NOT EXISTS issue (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT, code TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS idx_mrp_detail_run ON mrp_detail(run_id);
CREATE INDEX IF NOT EXISTS idx_aps_task_run ON aps_task(run_id);
CREATE INDEX IF NOT EXISTS idx_demand_gid ON demand(gid);
CREATE INDEX IF NOT EXISTS idx_demand_inv_code ON demand(inv_code);
CREATE INDEX IF NOT EXISTS idx_material_code ON material(code);
-- BOM 视图 / MRP 分类 都要按 GID JOIN 快照表；无索引时 route_line 全表扫描会让接口慢 4~5 秒
CREATE INDEX IF NOT EXISTS idx_route_line_gid ON route_line(gid);
CREATE INDEX IF NOT EXISTS idx_work_center_gid ON work_center(gid);
CREATE INDEX IF NOT EXISTS idx_work_cell_gid ON work_cell(gid);
CREATE INDEX IF NOT EXISTS idx_location_gid ON location(gid);
CREATE INDEX IF NOT EXISTS idx_material_gid ON material(gid);
CREATE INDEX IF NOT EXISTS idx_stock_uwm_code ON stock_uwm(mrl_code);
CREATE INDEX IF NOT EXISTS idx_stock_view_gid ON stock_view(mrl_gid);
CREATE INDEX IF NOT EXISTS idx_stock_balance_gid ON stock_balance(mrl_gid);
-- 考勤库只读快照（阶段 57/58）：班次→时段→休息段、人员/部门/班组、排班
CREATE TABLE IF NOT EXISTS att_shift (id TEXT PRIMARY KEY, shift_no TEXT, shift_name TEXT, work_hours REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS att_timeslot (id TEXT PRIMARY KEY, period_name TEXT, to_work_time TEXT, off_work_time TEXT, working_hours INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS att_break_time (id TEXT PRIMARY KEY, name TEXT, start_time TEXT, end_time TEXT);
CREATE TABLE IF NOT EXISTS att_shift_slot (shift_id TEXT, timeslot_id TEXT);
CREATE TABLE IF NOT EXISTS att_slot_break (timeslot_id TEXT, breaktime_id TEXT);
CREATE TABLE IF NOT EXISTS att_person (id TEXT PRIMARY KEY, pin TEXT, name TEXT, dept_id TEXT, status INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS att_dept (id TEXT PRIMARY KEY, code TEXT, name TEXT, parent_id TEXT);
CREATE TABLE IF NOT EXISTS att_group (id TEXT PRIMARY KEY, group_no TEXT, group_name TEXT);
CREATE INDEX IF NOT EXISTS idx_att_shift_no ON att_shift(shift_no);
CREATE INDEX IF NOT EXISTS idx_att_person_pin ON att_person(pin);
"""

SNAPSHOT_TABLES = (
    "demand", "bom", "material", "stock_view", "stock_balance", "stock_uwm", "route_product", "route_line",
    "route_op", "equip_op", "equipment", "op_cell", "work_cell", "work_center", "location", "calendar", "mold",
    "line_report", "goodsflow", "pack_work", "mrl_group",
    # 考勤库快照（由 tools/export_attendance.py 独立同步，不在 MES 同步里清空）
    "att_shift", "att_timeslot", "att_break_time", "att_shift_slot", "att_slot_break",
    "att_person", "att_dept", "att_group",
)
# 批次表由【提取订单】动作生成；重新同步 MES 快照时会清掉旧批次，避免下拉与 demand 对不上。
BATCH_TABLES = ("demand_batch",)


def connect():
    config.ensure_dirs()
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    # WAL 模式只在 init_db 里设置一次；每次连接都执行 journal_mode=WAL 会抢独占锁，
    # 在页面并发请求（快照+批次+明细）时直接报 database is locked。
    con.execute("PRAGMA busy_timeout=30000")
    return con


# 页面会并发发快照/批次/明细/计算请求，SQLite 并发写易报 locked 或 readonly。
# 本服务是单实例低频写入，事务串行化换取稳定，代价可忽略。
_DB_LOCK = threading.RLock()


@contextmanager
def tx():
    with _DB_LOCK:
        con = connect()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def init_db():
    config.ensure_dirs()
    con = connect()
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        locols = [r[1] for r in con.execute("PRAGMA table_info(location)")]
        if "pid" not in locols:
            con.execute("ALTER TABLE location ADD COLUMN pid TEXT DEFAULT ''")
        cols = [r[1] for r in con.execute("PRAGMA table_info(route_product)")]
        if "is_default" not in cols:
            con.execute("ALTER TABLE route_product ADD COLUMN is_default INTEGER")
        gfcols = [r[1] for r in con.execute("PRAGMA table_info(goodsflow)")]
        if "sxd_name" not in gfcols:
            con.execute("ALTER TABLE goodsflow ADD COLUMN sxd_name TEXT DEFAULT ''")
        pwcols = [r[1] for r in con.execute("PRAGMA table_info(pack_work)")]
        if "des_name" not in pwcols:
            con.execute("ALTER TABLE pack_work ADD COLUMN des_name TEXT DEFAULT ''")
        dcols = [r[1] for r in con.execute("PRAGMA table_info(demand)")]
        if "sxd_name" not in dcols:
            con.execute("ALTER TABLE demand ADD COLUMN sxd_name TEXT DEFAULT ''")
        if "trans_days" not in dcols:
            con.execute("ALTER TABLE demand ADD COLUMN trans_days REAL DEFAULT 0")
        for c, ddl in (("inv_name", "TEXT DEFAULT ''"), ("cus_name", "TEXT DEFAULT ''"),
                       ("cus_code", "TEXT DEFAULT ''"), ("src", "TEXT DEFAULT 'order'"),
                       ("order_qty", "REAL DEFAULT 0"), ("done_qty", "REAL DEFAULT 0"),
                       ("importer", "TEXT DEFAULT ''")):
            if c not in dcols:
                con.execute(f"ALTER TABLE demand ADD COLUMN {c} {ddl}")
        # 订单类型（1 正式订单 / 2 预示订单）：结果表补列并从来源表回填，便于全站统一着色
        pcols = [r[1] for r in con.execute("PRAGMA table_info(pack_task)")]
        if "so_type" not in pcols:
            con.execute("ALTER TABLE pack_task ADD COLUMN so_type INTEGER DEFAULT 1")
        if "pack_mode" not in pcols:
            con.execute("ALTER TABLE pack_task ADD COLUMN pack_mode TEXT DEFAULT ''")
            # 历史任务按 BZFS 回填包装方式：0=国内包装 / 1=海外包装 / 3=涂装包装
            con.execute("""UPDATE pack_task SET pack_mode=CASE CAST(bzfs AS INTEGER)
                           WHEN 0 THEN '国内包装' WHEN 1 THEN '海外包装' WHEN 3 THEN '涂装包装' ELSE '' END
                           WHERE pack_type LIKE '%包装班%'""")
        for c, ddl in (("due_date", "TEXT DEFAULT ''"), ("latest_finish", "TEXT DEFAULT ''"),
                       ("plan_start", "TEXT DEFAULT ''"), ("plan_end", "TEXT DEFAULT ''"),
                       ("need_people", "INTEGER DEFAULT 0"),
                       ("over_cap", "INTEGER DEFAULT 0"), ("late", "INTEGER DEFAULT 0"),
                       ("pack_child_code", "TEXT DEFAULT ''"), ("pack_child_name", "TEXT DEFAULT ''"),
                       ("latest_start", "TEXT DEFAULT ''"), ("late_start", "INTEGER DEFAULT 0"),
                       ("child_stock_qty", "REAL DEFAULT 0"), ("child_short_qty", "REAL DEFAULT 0"),
                       ("pack_delay", "INTEGER DEFAULT 0"), ("adjust", "INTEGER DEFAULT 0"),
                       ("warn", "TEXT DEFAULT ''")):
            if c not in pcols:
                con.execute(f"ALTER TABLE pack_task ADD COLUMN {c} {ddl}")
        acols = [r[1] for r in con.execute("PRAGMA table_info(aps_task)")]
        if "so_type" not in acols:
            con.execute("ALTER TABLE aps_task ADD COLUMN so_type INTEGER DEFAULT 1")
        con.execute("""UPDATE pack_task SET so_type=COALESCE((
                        SELECT d.so_type FROM demand d WHERE d.mid=pack_task.mid
                        AND d.so_code=pack_task.so_code AND d.inv_code=pack_task.inv_code
                        ORDER BY d.row_no LIMIT 1),1)""")
        con.execute("""UPDATE aps_task SET so_type=COALESCE((
                        SELECT m.source_type FROM mrp_detail m WHERE m.run_id=aps_task.mrp_run_id
                        AND m.so_code=aps_task.so_code AND m.inv_code=aps_task.inv_code
                        ORDER BY m.level DESC LIMIT 1),1)""")
        tcols = [r[1] for r in con.execute("PRAGMA table_info(material)")]
        if "sub_lead_days" not in tcols:
            con.execute("ALTER TABLE material ADD COLUMN sub_lead_days REAL DEFAULT 0")
        if "sub_lead_seconds" not in tcols:
            con.execute("ALTER TABLE material ADD COLUMN sub_lead_seconds REAL DEFAULT 0")
        bcols = [r[1] for r in con.execute("PRAGMA table_info(demand_batch)")]
        if "date_field" not in bcols:
            con.execute("ALTER TABLE demand_batch ADD COLUMN date_field TEXT DEFAULT 'pickup'")
        # 阶段99：区分「设定提取范围」与「实际数据范围」。历史批次没有设定值，用原 date_from/date_to 回填。
        if "req_date_from" not in bcols:
            con.execute("ALTER TABLE demand_batch ADD COLUMN req_date_from TEXT DEFAULT ''")
            con.execute("UPDATE demand_batch SET req_date_from=date_from")
        if "req_date_to" not in bcols:
            con.execute("ALTER TABLE demand_batch ADD COLUMN req_date_to TEXT DEFAULT ''")
            con.execute("UPDATE demand_batch SET req_date_to=date_to")
        mcols = [r[1] for r in con.execute("PRAGMA table_info(mrp_detail)")]
        if "item_type" not in mcols:
            con.execute("ALTER TABLE mrp_detail ADD COLUMN item_type TEXT")
        if "importer" not in mcols:
            con.execute("ALTER TABLE mrp_detail ADD COLUMN importer TEXT DEFAULT ''")
        # 阶段93：小时级交期（due_date 仍是纯日期，due_ts 精确到分钟）
        if "due_ts" not in mcols:
            con.execute("ALTER TABLE mrp_detail ADD COLUMN due_ts TEXT DEFAULT ''")
        # 阶段102：订单取货日 DGETDATE（demand.extract_date）。due_date 仍是最迟完工日，
        # 计算/复算/倒推全不动；明细展示与导出改用本列，方便按订单识别同一批。
        if "order_due_date" not in mcols:
            con.execute("ALTER TABLE mrp_detail ADD COLUMN order_due_date TEXT DEFAULT ''")
            # 历史批次回填：按同 run 的顶层发行号从 demand 取回订单取货日。
            con.execute("""UPDATE mrp_detail SET order_due_date=(
                    SELECT MAX(d.extract_date) FROM demand d
                    WHERE d.so_code=mrp_detail.so_code AND d.extract_date<>'')
                WHERE IFNULL(order_due_date,'')='' AND so_code<>''""")
        ccols = [r[1] for r in con.execute("PRAGMA table_info(work_cell)")]
        if "work_center_gid" not in ccols:
            con.execute("ALTER TABLE work_cell ADD COLUMN work_center_gid TEXT DEFAULT ''")
        mcols = [r[1] for r in con.execute("PRAGMA table_info(mold)")]
        for c, ddl in (("mold_code", "TEXT DEFAULT ''"), ("mold_name", "TEXT DEFAULT ''")):
            if c not in mcols:
                con.execute(f"ALTER TABLE mold ADD COLUMN {c} {ddl}")
        wccols = [r[1] for r in con.execute("PRAGMA table_info(work_center)")]
        if "location_gid" not in wccols:
            con.execute("ALTER TABLE work_center ADD COLUMN location_gid TEXT DEFAULT ''")
        if "is_outsourcing" not in wccols:
            con.execute("ALTER TABLE work_center ADD COLUMN is_outsourcing INTEGER DEFAULT 0")
        if "class_flag" not in wccols:
            con.execute("ALTER TABLE work_center ADD COLUMN class_flag INTEGER DEFAULT 0")
        acols = [r[1] for r in con.execute("PRAGMA table_info(aps_task)")]
        if "area_name" not in acols:
            con.execute("ALTER TABLE aps_task ADD COLUMN area_name TEXT DEFAULT ''")
        if "work_center_name" not in acols:
            con.execute("ALTER TABLE aps_task ADD COLUMN work_center_name TEXT DEFAULT ''")
        if "inv_name" not in acols:
            con.execute("ALTER TABLE aps_task ADD COLUMN inv_name TEXT DEFAULT ''")
        for c, ddl in (("punch", "REAL DEFAULT 0"), ("weldpoint", "REAL DEFAULT 0"),
                       ("manning", "REAL DEFAULT 0")):
            if c not in acols:
                con.execute(f"ALTER TABLE aps_task ADD COLUMN {c} {ddl}")
        con.commit()
    finally:
        con.close()


def replace_snapshot(con, table, columns, rows):
    assert table in SNAPSHOT_TABLES, table
    con.execute(f"DELETE FROM {table}")
    if not rows:
        return 0
    ph = ",".join("?" for _ in columns)
    con.executemany(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({ph})", rows)
    return len(rows)


def rows(con, sql, params=()):
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def set_meta(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES (?,?)", (k, str(v)))
