"""独立排产服务 REST API。所有写操作只落自有 SQLite，MES 只读。"""
import csv
import datetime
import io
import json
import os
import secrets
import subprocess
import sys
import time
from typing import List, Optional

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from app import config, engine, store, ora, mapping, audit, extract, packaging, analysis, workcal, shiftcal, excal, version, xlsx, autosync

# 导出 Excel 时强制文本样式的字段（编码/标识类，避免丢前导零、长编码变科学计数法）
_TEXT_FIELD_KEYS = {"inv_code", "so_code", "parent_code", "cus_code", "pack_child_code",
                    "item_code", "material_code", "code", "row_no", "mid", "run_id"}

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx_cols(columns):
    """columns: [(字段名, 中文表头)] -> 需强制文本的列下标列表"""
    return [i for i, (k, _) in enumerate(columns) if k in _TEXT_FIELD_KEYS]


def _xlsx_response(rows, columns, filename, row_style_fn=None):
    """按 columns 定义导出 xlsx，编码列文本、数值列可计算。
    row_style_fn(row) -> dict(fill/font/bold)，可选，用于带出页面警示行底色。"""
    headers = [t for _, t in columns]
    body = [[r.get(k) for k, _ in columns] for r in rows]
    styles = [row_style_fn(r) for r in rows] if row_style_fn else None
    return Response(content=xlsx.build_xlsx(headers, body, _xlsx_cols(columns), styles),
                    media_type=_XLSX_MIME,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _as_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _pack_row_style(r):
    """包装计划行底色，与前端 rowClass() 同规则（红/黄/橙/淡黄）。"""
    fill = font = None
    bold = False
    if _as_num(r.get("late")) == 1 or _as_num(r.get("late_start")) == 1 or \
       (r.get("spec_source") and "未匹配包装工时" in str(r.get("spec_source")) and "包装班" in str(r.get("pack_type") or "")):
        fill, font, bold = "FFFFE9E9", "FFB71C1C", True           # 超期/晚于最迟/缺工时 → 红
    elif r.get("warn"):
        fill, font = "FFFFF7E6", "FF7A5200"                        # 预警 → 黄
    elif _as_num(r.get("over_cap")) == 1:
        fill, font = "FFFFF1E0", "FFB26A00"                        # 超配员 → 橙
    elif _as_num(r.get("adjust")) == 1:
        fill, font = "FFFFF7F7", None                              # 让位调整 → 淡红
    elif str(r.get("so_type")) == "2":
        fill = "FFFFF7E6"                                          # 预示订单 → 淡黄
    return {"fill": fill, "font": font, "bold": bold}

app = FastAPI(title="自动排产服务", version=version.VERSION, description="MRP + APS 独立服务，MES 只读，结果写自有库，取数字段全可配置")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"]
)

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 只读浏览模式的后端硬拦截（阶段 98）：前端隐藏写入口之外的第二道保险。
# 只对领取了「主页面只读令牌」的请求生效；日历 viewer 令牌走原有逻辑，异常仍可登记。
_READONLY_WRITE_ALLOW = {"/api/export/xlsx", "/api/view/readonly/enter"}
_READONLY_DENY_GET_PREFIX = ("/api/admin/", "/api/mapping", "/api/meta/",
                             "/api/plan-categories", "/api/process-types", "/api/calendar-plan")


@app.middleware("http")
async def readonly_guard(request: Request, call_next):
    tok = request.headers.get("X-Admin-Token") or ""
    if not tok or tok not in _READONLY_TOKENS:
        return await call_next(request)
    if _READONLY_TOKENS[tok] < time.time():
        _READONLY_TOKENS.pop(tok, None)
        return JSONResponse(status_code=401, content={"detail": "浏览会话已过期，请重新打开页面"})
    path = request.url.path
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and path not in _READONLY_WRITE_ALLOW:
        return JSONResponse(status_code=403, content={"detail": "浏览模式仅可查看和导出，不能修改数据"})
    if request.method == "GET" and path.startswith(_READONLY_DENY_GET_PREFIX):
        return JSONResponse(status_code=403, content={"detail": "浏览模式不可查看后台配置"})
    return await call_next(request)


# 后台管理令牌（进程内，1 小时过期；重启后需重新登录）
_ADMIN_TOKENS = {}
# 浏览模式令牌（阶段 76：免密 /calendar?view=1，只读出勤 + 可改异常；同样 1 小时过期）
_VIEWER_TOKENS = {}
# 主页面只读浏览令牌（阶段 98：/?view=1 免密，30 天有效，仅存前端内存；不碰上面的日历 viewer）
_READONLY_TOKENS = {}
_READONLY_SECONDS = 30 * 24 * 3600


def _check_admin(token: Optional[str]):
    if not token or _ADMIN_TOKENS.get(token, 0) < time.time():
        _ADMIN_TOKENS.pop(token, None)
        raise HTTPException(status_code=401, detail="后台配置需要密码登录")


def _check_read(token: Optional[str]):
    """读权限：admin token 或 viewer token 均可通过（出勤读出勤配置/选项/预览、异常读）。"""
    if not token:
        raise HTTPException(status_code=401, detail="需要登录或浏览模式令牌")
    if _ADMIN_TOKENS.get(token, 0) >= time.time():
        return token
    if _VIEWER_TOKENS.get(token, 0) >= time.time():
        return token
    _ADMIN_TOKENS.pop(token, None)
    _VIEWER_TOKENS.pop(token, None)
    raise HTTPException(status_code=401, detail="会话已过期，请重新打开页面")


def _check_exception_write(token: Optional[str]):
    """异常写权限：admin 或 viewer 均可（阶段 76：计划员浏览模式可登记/修改异常）。"""
    _check_read(token)


def _check_cal_read(token: Optional[str]):
    """出勤页读接口：CALENDAR_NO_AUTH=1 时免密；关闭后沿用原 admin/viewer 令牌。"""
    if config.calendar_no_auth():
        return token
    return _check_read(token)


def _check_cal_write(token: Optional[str]):
    """出勤页写接口：默认免密；关闭开关后必须后台登录。"""
    if config.calendar_no_auth():
        return token
    return _check_admin(token)


def _check_cal_exception_write(token: Optional[str]):
    """异常登记写接口：默认免密；关闭开关后沿用 admin/viewer 令牌。"""
    if config.calendar_no_auth():
        return token
    return _check_exception_write(token)


def _admin_token(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return x_admin_token


def _csv_value(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return ("%.4f" % v).rstrip("0").rstrip(".")
    return str(v)


def _csv_response(rows, columns, filename):
    """columns: [(字段名, 中文表头)]；Excel 直接打开需 UTF-8 BOM。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([title for _, title in columns])
    for r in rows:
        w.writerow([_csv_value(r.get(key)) for key, _ in columns])
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _like(q):
    return "%" + (q or "").strip() + "%"


def _plan_case():
    """构造 MRP 明细分类 SQL 片段：返回 (CASE表达式, 参数列表, 规则元数据)。
    分类依据 = 工作中心对应区域（route_gid→route_line→work_center→location）；
    规则来自 config/plan_categories.json，改配置不改源码。命中第一条规则即归类。"""
    cfg = config.load_plan_categories()
    whens, args = [], []
    for r in cfg["rules"]:
        conds = []
        for p in (r.get("code_prefixes") or []):
            # 编码前缀（采购 01/04）：用 SUBSTR 匹配，避免 LIKE 通配符歧义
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


# MRP 明细公共 SELECT：JOIN 出区域名，并计算分类 plan_key
# material 存在少量重复 code（如 01000100010003），用聚合子查询去重，避免明细行被放大
_MRP_JOIN = (" FROM mrp_detail d "
             "LEFT JOIN (SELECT code, MAX(name) AS name FROM material GROUP BY code) m ON m.code=d.inv_code "
             "LEFT JOIN route_line rl ON d.route_gid=rl.gid "
             "LEFT JOIN work_center wc ON rl.wc_gid=wc.gid "
             "LEFT JOIN location l ON wc.location_gid=l.gid ")


def _plan_label(plan, cfg):
    if not plan:
        return cfg.get("all_label", "拆分列表")
    for r in cfg["rules"]:
        if r["key"] == plan:
            return r["label"]
    return plan


class ExtractReq(BaseModel):
    date_from: str
    date_to: str
    note: str = ""
    ccode: str = ""   # 正式需求批次号；填了就按 S0_MRP_SODETAILS 原样提取，便于对账
    date_field: str = "pickup"   # pickup=取货日 DGETDATE（默认）；arrival=到货日 DARRIVEDATE


class MrpReq(BaseModel):
    limit: int = 0            # 0 = 全算（页面无此控件，仅供 API 压测用）
    so_types: Optional[List[int]] = None
    mid: Optional[str] = None   # 需求提取批次（不传则自动取最新批次）
    date_from: Optional[str] = None   # 取货日期起（DGETDATE，YYYY-MM-DD）
    date_to: Optional[str] = None     # 取货日期止（DGETDATE，YYYY-MM-DD）
    expand_purchase: Optional[bool] = None   # 外购件(01/04)是否展开 BOM；None=跟随配置(默认开)


class ApsReq(BaseModel):
    mrp_run_id: str
    limit: Optional[int] = None
    scheme: Optional[str] = None  # 出勤方案（方案1~4）；不传=用 active_scheme


@app.on_event("startup")
def on_start():
    store.init_db()
    # 历史提取批次的物料名可能为空：用物料主数据快照补齐，不碰 MES
    extract.backfill_inv_names()
    # 阶段100：每日自动同步调度线程（daemon，随服务进程退出，不新增系统计划任务）
    autosync.start()


@app.get("/api/health")
def health():
    d = version.info()
    d["ok"] = True
    d["time"] = datetime.datetime.now().isoformat(timespec="seconds")
    return d


def _mes_url():
    return f"{config.MES_HOST}:{config.MES_PORT}/{config.MES_SERVICE}"


@app.get("/api/snapshot")
def snapshot():
    with store.tx() as con:
        meta = {r["k"]: r["v"] for r in store.rows(con, "SELECT k,v FROM meta")}
        counts = {}
        for t in store.SNAPSHOT_TABLES:
            counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    body = {
        "meta": meta, "counts": counts, "db": config.DB_PATH,
        # 页面顶部展示当前 MES 连接（口令不外泄；只读数据源）
        "mes": {
            "host": config.MES_HOST, "port": config.MES_PORT,
            "service": config.MES_SERVICE, "user": config.MES_USER,
            "url": _mes_url(),
        },
        "auto_sync": autosync.status(),
    }
    # 浏览器不得缓存：改服务器/重新同步后必须拿到最新时间与行数
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@app.post("/api/sync")
def sync(start: str = "2026-01-01", end: str = "2026-03-01"):
    """手动重新同步。保持旧行为：快照整表替换后清空需求批次，需重新【提取订单】。"""
    with autosync.SYNC_LOCK:
        try:
            return autosync.run_once(start, end, clear_demand_batches=True, source="manual")
        except ValueError as ex:
            raise HTTPException(400, str(ex))
        except TimeoutError as ex:
            raise HTTPException(504, str(ex))
        except RuntimeError as ex:
            raise HTTPException(500, str(ex))


@app.post("/api/mrp/run")
def run_mrp(req: MrpReq):
    with store.tx() as con:
        rid, demands, details, issues, mid = engine.Planner(con).run_mrp(
            req.limit, req.so_types, req.mid, req.date_from, req.date_to, req.expand_purchase)
    return {"run_id": rid, "demands": demands, "details": details, "issues": issues, "mid": mid,
            "date_from": req.date_from, "date_to": req.date_to,
            "expand_purchase": config.EXPAND_PURCHASE if req.expand_purchase is None else req.expand_purchase}


@app.post("/api/demand/extract")
def demand_extract(req: ExtractReq):
    """按正式版口径从 MES 只读取数（SO_MRP + 最新预示），在自有库生成需求批次。"""
    try:
        return {"ok": True, **extract.extract(req.date_from, req.date_to, req.note, req.ccode,
                                              req.date_field)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, "提取失败: " + str(e))


@app.get("/api/demand/batches")
def demand_batches():
    """【提取订单】生成的需求批次列表。"""
    with store.tx() as con:
        return store.rows(con, "SELECT * FROM demand_batch ORDER BY created_at DESC, batch DESC")


_DEMAND_LINE_COLS = [
    ("so_code", "发行号"), ("row_no", "行号"), ("inv_code", "物料编码"),
    ("inv_name", "物料名称"), ("cus_name", "客户"), ("cus_code", "客户编码"),
    ("qty", "剩余需求数量"), ("order_qty", "订单原始数量"), ("done_qty", "已完工数量"),
    ("shipped", "已发数量"), ("importer", "导入人"), ("due_date", "到货日"),
    ("extract_date", "取货日"), ("so_type", "类型(1订单/2预示)"), ("src", "来源"),
    ("trans_days", "运输入库提前期"),
]


def _demand_where(mid, q):
    where, args = "WHERE mid=?", [mid]
    if (q or "").strip():
        k = _like(q)
        where += (" AND (inv_code LIKE ? OR IFNULL(inv_name,'') LIKE ? OR IFNULL(so_code,'') LIKE ? "
                  "OR IFNULL(cus_name,'') LIKE ? OR IFNULL(cus_code,'') LIKE ? "
                  "OR IFNULL(importer,'') LIKE ?)")
        args.extend([k] * 6)
    return where, args


@app.get("/api/demand/batch/{mid}/lines")
def demand_lines(mid: str, limit: int = Query(500, le=10000), offset: int = 0, q: str = ""):
    """查看某个需求批次的订单明细（正式订单 + 最新预示）。q 可搜物料/发行号/客户/导入人。"""
    where, args = _demand_where(mid, q)
    with store.tx() as con:
        total = con.execute("SELECT COUNT(*) FROM demand " + where, tuple(args)).fetchone()[0]
        rows = store.rows(
            con,
            "SELECT so_code,row_no,inv_code,inv_name,cus_name,cus_code,qty,shipped,due_date,"
            "extract_date,so_type,src,trans_days,order_qty,done_qty,importer FROM demand " + where +
            " ORDER BY so_type,extract_date,so_code LIMIT ? OFFSET ?",
            tuple(args + [limit, offset]),
        )
        return {"total": total, "rows": rows}


@app.get("/api/demand/batch/{mid}/export")
def demand_batch_export(mid: str, q: str = "", fmt: str = "csv"):
    """导出需求批次明细（不受页面 1000 行显示上限约束，跟随搜索词）。fmt=xlsx 导出 Excel。"""
    where, args = _demand_where(mid, q)
    with store.tx() as con:
        rows = store.rows(con, "SELECT * FROM demand " + where +
                          " ORDER BY so_type,extract_date,so_code", tuple(args))
    if fmt == "xlsx":
        return _xlsx_response(rows, _DEMAND_LINE_COLS, "demand_" + str(mid)[:12] + ".xlsx")
    return _csv_response(rows, _DEMAND_LINE_COLS, "demand_" + str(mid)[:12] + ".csv")


class XlsxExportBody(BaseModel):
    headers: List[str]
    rows: List[List]
    text_cols: List[int] = []
    row_styles: List[dict] = []
    filename: str = "export.xlsx"


@app.post("/api/export/xlsx")
def export_xlsx(body: XlsxExportBody):
    """通用 Excel 导出：前端本地生成的表格（二维汇总/BOM/甘特/负荷等）把数据 POST 过来。
    用纯标准库生成，不依赖 openpyxl；编码列由 text_cols 指定强制文本，
    row_styles 可带每行底色/字色（与页面警示色一致）。"""
    data = xlsx.build_xlsx(body.headers, body.rows, body.text_cols, body.row_styles)
    return Response(content=data, media_type=_XLSX_MIME,
                    headers={"Content-Disposition": f'attachment; filename="{body.filename}"'})


@app.delete("/api/demand/batch/{mid}")
def demand_batch_delete(mid: str):
    """删除提取批次（只删自有库，不碰 MES）。"""
    n = extract.delete_batch(mid)
    return {"ok": True, "deleted_lines": n}


@app.get("/api/demand/preview")
def demand_preview(mid: str = "", date_from: str = "", date_to: str = ""):
    """按需求批次 + 取货日期范围预览待算需求（不计算，仅统计）。
    与 MRP 一致：未指定 mid 时自动取批次号最新的那个提取批次。"""
    if not mid:
        with store.tx() as con:
            r = con.execute("SELECT mid FROM demand WHERE mid IS NOT NULL AND mid<>'' "
                            "GROUP BY mid ORDER BY MAX(batch) DESC LIMIT 1").fetchone()
            mid = r[0] if r else ""
    # 阶段101：净需求=订单未完数量(qty)，已发数量(FHNUM)不参与计算
    sql = "SELECT COUNT(*) lines, SUM(qty) open_qty, MIN(extract_date) d0, MAX(extract_date) d1 FROM demand WHERE qty>0"
    args = []
    if mid:
        sql += " AND mid=?"
        args.append(mid)
    if date_from:
        sql += " AND extract_date>=?"
        args.append(date_from)
    if date_to:
        sql += " AND extract_date<=?"
        args.append(date_to)
    with store.tx() as con:
        r = con.execute(sql, tuple(args)).fetchone()
        b = con.execute("SELECT MAX(batch) FROM demand WHERE mid=?", (mid,)).fetchone() if mid else None
        return {"lines": r[0] or 0, "open_qty": round(r[1] or 0, 2),
                "date_min": r[2], "date_max": r[3], "mid": mid or "(无批次)",
                "batch": b[0] if b else ""}


@app.get("/api/mrp/runs")
def mrp_runs():
    """MRP 批次列表：每行带需求来源 MID、异常数，供页面列表展示。"""
    with store.tx() as con:
        rows = store.rows(con, "SELECT * FROM mrp_run ORDER BY created_at DESC LIMIT 50")
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["mid"] = (json.loads(d.get("params") or "{}").get("mid") or "")
            except (ValueError, TypeError):
                d["mid"] = ""
            d["issue_count"] = con.execute(
                "SELECT COUNT(*) FROM issue WHERE run_id=?", (d["run_id"],)).fetchone()[0]
            names = [r[0] for r in con.execute(
                "SELECT DISTINCT importer FROM mrp_detail WHERE run_id=? AND importer<>'' "
                "ORDER BY importer", (d["run_id"],))]
            d["importers"] = "、".join(names[:5]) + ("等" if len(names) > 5 else "")
            out.append(d)
        return out


@app.get("/api/mrp/{run_id}/details")
def mrp_details(run_id: str, limit: int = Query(500, le=10000), q: str = "", plan: str = ""):
    """MRP 明细。q 可搜物料编码/名称、发行号、父件、导入人；plan 按分类过滤（CG/WW/CY/HJ/TZ，空=拆分列表全部）。"""
    case, case_args, cfg = _plan_case()
    # 阶段102：「取货日」列显示订单上的取货日 DGETDATE（order_due_date），
    # 无值(历史批次)回退到 due_date(最迟完工日)。due_date 本身与计算/复算/倒推均不变。
    sql = ("SELECT d.*, COALESCE(NULLIF(d.order_due_date,''), d.due_date) AS eff_due_date, "
           "IFNULL(m.name,'') AS inv_name, IFNULL(l.name,'') AS area_name, "
           "IFNULL(wc.name,'') AS work_center_name, (" + case + ") AS plan_key" + _MRP_JOIN + " WHERE d.run_id=?")
    args = case_args + [run_id]
    if (q or "").strip():
        k = _like(q)
        sql += (" AND (d.inv_code LIKE ? OR IFNULL(m.name,'') LIKE ? OR d.so_code LIKE ? "
                "OR d.parent_code LIKE ? OR IFNULL(d.importer,'') LIKE ?)")
        args.extend([k] * 5)
    if (plan or "").strip():
        sql += " AND (" + case + ") = ?"
        args.extend(case_args + [plan.strip()])
    # 阶段103：按订单 BOM 排序——同一发行号连续、顶层L0在前、子件按层级、同层按物料编码；
    # due_ts 仅作稳定 tie-breaker（同发行号同层同物料的多行仍按最迟完工时刻）。计算口径不变。
    sql += " ORDER BY d.so_code,d.level,d.inv_code,d.due_ts LIMIT ?"
    args.append(limit)
    with store.tx() as con:
        rows = store.rows(con, sql, tuple(args))
    for r in rows:  # 阶段102：取货日列显示订单取货日，历史回退最迟完工日
        r["due_date"] = r.pop("eff_due_date", "") or r.get("due_date", "")
    return rows


@app.get("/api/mrp/{run_id}/plan_counts")
def mrp_plan_counts(run_id: str, q: str = ""):
    """各分类明细条数（跟随搜索词），供前端分类标签角标。"""
    case, case_args, cfg = _plan_case()
    sql = "SELECT (" + case + ") AS plan_key, COUNT(*) AS n" + _MRP_JOIN + " WHERE d.run_id=?"
    args = case_args + [run_id]
    if (q or "").strip():
        k = _like(q)
        sql += (" AND (d.inv_code LIKE ? OR IFNULL(m.name,'') LIKE ? OR d.so_code LIKE ? "
                "OR d.parent_code LIKE ? OR IFNULL(d.importer,'') LIKE ?)")
        args.extend([k] * 5)
    sql += " GROUP BY plan_key"
    with store.tx() as con:
        rows = store.rows(con, sql, tuple(args))
    counts = {r["plan_key"]: r["n"] for r in rows}
    tabs = [{"key": "", "label": cfg.get("all_label", "拆分列表"), "count": sum(counts.values())}]
    for r in cfg["rules"]:
        tabs.append({"key": r["key"], "label": r["label"], "count": counts.get(r["key"], 0)})
    other = counts.get(cfg.get("fallback_key", "ALL"), 0)
    if other:
        tabs.append({"key": cfg.get("fallback_key", "ALL"),
                     "label": cfg.get("fallback_label", "其他"), "count": other})
    return {"tabs": tabs}


@app.get("/api/mrp/{run_id}/details/export")
def mrp_details_export(run_id: str, q: str = "", plan: str = "", fmt: str = "csv"):
    """导出 MRP 明细 CSV（全量，跟随搜索词与分类）。"""
    case, case_args, cfg = _plan_case()
    # 阶段102：「取货日」列显示订单上的取货日 DGETDATE（order_due_date），
    # 无值(历史批次)回退到 due_date(最迟完工日)。due_date 本身与计算/复算/倒推均不变。
    sql = ("SELECT d.*, COALESCE(NULLIF(d.order_due_date,''), d.due_date) AS eff_due_date, "
           "IFNULL(m.name,'') AS inv_name, IFNULL(l.name,'') AS area_name, "
           "IFNULL(wc.name,'') AS work_center_name, (" + case + ") AS plan_key" + _MRP_JOIN + " WHERE d.run_id=?")
    args = case_args + [run_id]
    if (q or "").strip():
        k = _like(q)
        sql += (" AND (d.inv_code LIKE ? OR IFNULL(m.name,'') LIKE ? OR d.so_code LIKE ? "
                "OR d.parent_code LIKE ? OR IFNULL(d.importer,'') LIKE ?)")
        args.extend([k] * 5)
    if (plan or "").strip():
        sql += " AND (" + case + ") = ?"
        args.extend(case_args + [plan.strip()])
    # 阶段103：与页面列表同口径——同一发行号连续、顶层在前、子件按层级、同层按物料编码
    sql += " ORDER BY d.so_code,d.level,d.inv_code,d.due_ts"
    with store.tx() as con:
        rows = store.rows(con, sql, tuple(args))
    for r in rows:  # 阶段102：取货日列显示订单取货日，历史回退最迟完工日
        r["due_date"] = r.pop("eff_due_date", "") or r.get("due_date", "")
    cols = [("level", "层级"), ("plan_key", "分类"), ("area_name", "区域"),
            ("work_center_name", "工作中心"), ("item_type", "类型"), ("inv_code", "物料编码"),
            ("inv_name", "零件号"), ("so_code", "发行号"), ("parent_code", "父件"),
            ("importer", "导入人"), ("gross_qty", "毛需求"), ("stock_qty", "可用库存"),
            ("net_qty", "净需求"), ("due_date", "取货日"), ("due_ts", "最迟完工时刻"),
            ("lead_days", "提前期(天)"), ("plan_start", "计划开工")]
    # 文件名只用 ASCII（HTTP 头不支持中文），中文分类标签在 CSV 的「分类」列里
    suffix = ("_" + plan.strip()) if (plan or "").strip() else ""
    if fmt == "xlsx":
        return _xlsx_response(rows, cols, "mrp_" + str(run_id)[:12] + suffix + ".xlsx")
    return _csv_response(rows, cols, "mrp_" + str(run_id)[:12] + suffix + ".csv")


def _pivot_payload(rows, day_key):
    """把 (物料,日期,数量) 明细转成物料编码 × 日期的二维结构。"""
    dates = sorted({str(r[day_key] or "") for r in rows})
    by = {}
    for r in rows:
        code = str(r["inv_code"] or "")
        item = by.setdefault(code, {"inv_code": code, "inv_name": r["inv_name"] or "",
                                    "cells": {}, "total": 0.0})
        day = str(r[day_key] or "")
        val = float(r["qty"] or 0)
        item["cells"][day] = item["cells"].get(day, 0.0) + val
        item["total"] += val
    out = sorted(by.values(), key=lambda x: (-x["total"], x["inv_code"]))
    return {"dates": dates, "rows": out,
            "total": round(sum(x["total"] for x in out), 4)}


@app.get("/api/demand/batch/{mid}/pivot")
def demand_pivot(mid: str, date_field: str = "extract_date"):
    """需求批次二维汇总：按物料编码汇总剩余需求数量，日期横向展开。
    date_field=extract_date(取货日，默认) | due_date(到货日)。"""
    field = "due_date" if date_field == "due_date" else "extract_date"
    with store.tx() as con:
        rows = store.rows(con,
            "SELECT d.inv_code, "
            "MAX(IFNULL(NULLIF(TRIM(d.inv_name),''),m.name)) AS inv_name, "
            f"d.{field} AS day, SUM(d.qty) AS qty FROM demand d "
            "LEFT JOIN (SELECT code,MAX(name) name FROM material GROUP BY code) m "
            "ON m.code=d.inv_code "
            f"WHERE d.mid=? GROUP BY d.inv_code,d.{field} ORDER BY d.inv_code,d.{field}",
            (mid,))
    return _pivot_payload(rows, "day")


@app.get("/api/mrp/{run_id}/pivot")
def mrp_pivot(run_id: str, date_field: str = "due_date"):
    """MRP 二维汇总：订单按日期、预示按 ISO 周分轴展开净需求。
    物料行在名称后附：订单合计差额 / 预示合计差额 / 订单最近日期 / 缺件日期（最早计划开工）。
    date_field=due_date(到货日，默认) | plan_start(计划开工) | order_due_date(订单取货日 DGETDATE，阶段104)。
    订单取货日取 mrp_detail.order_due_date；历史批次无值时回退到 due_date（与明细「取货日」列同口径）。"""
    field = ("plan_start" if date_field == "plan_start"
             else "order_due_date" if date_field == "order_due_date" else "due_date")
    with store.tx() as con:
        rows = store.rows(con,
            "SELECT d.inv_code, IFNULL(NULLIF(TRIM(m.name),''),d.inv_code) AS inv_name, "
            "d.so_code, d.due_date, d.plan_start, d.order_due_date, d.route_gid, d.net_qty AS qty "
            "FROM mrp_detail d "
            "LEFT JOIN (SELECT code,MAX(name) name FROM material GROUP BY code) m ON m.code=d.inv_code "
            "WHERE d.run_id=? AND d.net_qty>0 ORDER BY d.inv_code,d." + field,
            (run_id,))
        # 工作中心与 MRP 明细 / BOM 视图同链路：route_gid → route_line → work_center。
        # 用内存映射取，避免再 JOIN route_line（曾导致 BOM 查询 3.6 秒全表扫描）。
        wc_by_gid = {r["gid"]: str(r["name"] or "")
                     for r in store.rows(con, "SELECT gid,name FROM work_center")}
        rl_wc_by_gid = {r["gid"]: r["wc_gid"]
                        for r in store.rows(con, "SELECT gid,wc_gid FROM route_line")}
        wc_area_by_gid = {r["gid"]: str(r["location_gid"] or "")
                          for r in store.rows(con, "SELECT gid,location_gid FROM work_center")}
        loc_by_gid = {r["gid"]: str(r["name"] or "")
                      for r in store.rows(con, "SELECT gid,name FROM location")}
        shop_by_wc, shop_by_area = _calendar_shop_maps()
        codes = {str(r["inv_code"] or "") for r in rows}
        makeable = _pivot_makeable(con, codes)
    for r in rows:
        wc = wc_by_gid.get(rl_wc_by_gid.get(str(r.get("route_gid") or ""), ""), "")
        area = loc_by_gid.get(wc_area_by_gid.get(
            rl_wc_by_gid.get(str(r.get("route_gid") or ""), ""), ""), "")
        r["work_center"] = wc
        r["area_name"] = area
        r["shop"] = shop_by_wc.get(wc) or shop_by_area.get(area) or ""
        # 阶段104：按订单取货日汇总时，历史批次无 order_due_date 的行回退到 due_date
        if field == "order_due_date" and not str(r.get("order_due_date") or "").strip():
            r["order_due_date"] = str(r.get("due_date") or "")
    extra = {
        "shops": sorted({r["shop"] for r in rows if r["shop"]}),
        "makeable": makeable,
    }
    return _split_pivot_payload(rows, field, field, extra)


def _calendar_shop_maps():
    """出勤日历里维护的「车间 → 工作中心/区域」 inversion 映射。

    兼容月度结构（取 active_month，否则取首月）与老单套结构。
    返回 (工作中心名 -> 车间名, 区域名 -> 车间名)。
    """
    by_wc, by_area, _ = config.calendar_shop_maps()
    return by_wc, by_area


def _pivot_makeable(con, codes):
    """二维汇总「当前可制件数」：直接子件 MES 可用库存 ÷ BOM 单位用量，取最小值后向下取整。

    - 子件库存口径与 MRP 扣库一致：stock_balance.qty（结存）− material.safe_qty，不足 0 记 0。
    - 同编码物料取快照最后一行（与 engine 的 mat[code] 行为一致）。
    - 没有直接 BOM 子件（典型如外购件）返回 None，由前端标记「无BOM」。
    """
    children = {}
    for r in store.rows(con, "SELECT parent,child,qty FROM bom"):
        children.setdefault(str(r["parent"] or ""), []).append(r)
    mat = {}
    for r in store.rows(con, "SELECT code,gid,safe_qty FROM material"):
        mat[str(r["code"] or "")] = r
    stock = {str(r["mrl_gid"] or ""): float(r["qty"] or 0)
             for r in store.rows(con, "SELECT mrl_gid,qty FROM stock_balance")}
    avail = {code: max(stock.get(str(row["gid"] or ""), 0.0) - float(row["safe_qty"] or 0), 0.0)
             for code, row in mat.items()}
    out = {}
    for code in codes:
        kids = children.get(str(code) or "", [])
        vals = []
        for kid in kids:
            qty = float(kid["qty"] or 0)
            if qty <= 0:
                continue
            vals.append(avail.get(str(kid["child"] or ""), 0.0) / qty)
        out[code] = int(min(vals)) if vals else None
    return out


def _split_pivot_payload(rows, day_key, date_field, extra=None):
    """订单按日期逐日展开、预示按 ISO 周汇总；只统计净需求 > 0 的行。
    订单最近日期取订单差额行的最新日期；缺件日期取该物料最早计划开工日。"""
    order_days, week_set = set(), set()
    by = {}
    for r in rows:
        code = str(r["inv_code"] or "")
        item = by.setdefault(code, {
            "inv_code": code, "inv_name": r["inv_name"] or "", "work_center": "",
            "area_name": "", "shop": "",
            "order_gap": 0.0, "forecast_gap": 0.0,
            "order_days_seen": [], "plan_starts": [],
            "order_cells": {}, "forecast_week_cells": {},
        })
        if not item["work_center"]:
            item["work_center"] = str(r.get("work_center") or "")
        if not item["area_name"]:
            item["area_name"] = str(r.get("area_name") or "")
        if not item["shop"]:
            item["shop"] = str(r.get("shop") or "")
        net = float(r["qty"] or 0)
        day = str(r[day_key] or "")
        if str(r.get("so_code") or "").strip():
            item["order_gap"] += net
            if day:
                order_days.add(day)
                item["order_days_seen"].append(day)
                item["order_cells"][day] = item["order_cells"].get(day, 0.0) + net
        else:
            item["forecast_gap"] += net
            wk = _iso_week(day) or "未填"
            week_set.add(wk)
            item["forecast_week_cells"][wk] = item["forecast_week_cells"].get(wk, 0.0) + net
        ps = str(r.get("plan_start") or "")
        if ps:
            item["plan_starts"].append(ps)
    out = []
    for item in by.values():
        item["order_gap"] = round(item["order_gap"], 4)
        item["forecast_gap"] = round(item["forecast_gap"], 4)
        item["gap_total"] = round(item["order_gap"] + item["forecast_gap"], 4)
        item["order_last_date"] = max(item.pop("order_days_seen")) if item["order_days_seen"] else ""
        item["shortage_date"] = min(item.pop("plan_starts")) if item["plan_starts"] else ""
        makeable = (extra or {}).get("makeable", {}).get(item["inv_code"])
        item["makeable_qty"] = makeable
        if makeable is None:
            item["status"] = "NOBOM"
        elif makeable >= item["gap_total"]:
            item["status"] = "OK"
        else:
            item["status"] = "SHORT"
        out.append(item)
    out.sort(key=lambda x: (-x["gap_total"], x["inv_code"]))
    order_cols, week_cols = sorted(order_days), sorted(week_set)
    return {
        "mode": "split", "date_field": date_field,
        "order_cols": order_cols, "week_cols": week_cols,
        "week_labels": {w: _week_label(w) for w in week_cols},
        "shops": (extra or {}).get("shops", []),
        "rows": out,
        "totals": {
            "order_gap": round(sum(x["order_gap"] for x in out), 4),
            "forecast_gap": round(sum(x["forecast_gap"] for x in out), 4),
            "gap_total": round(sum(x["gap_total"] for x in out), 4),
        },
        "counts": {
            "parts": len(out),
            "order_lines": sum(1 for r in rows if str(r.get("so_code") or "").strip()),
            "forecast_lines": sum(1 for r in rows if not str(r.get("so_code") or "").strip()),
            "producible": sum(1 for x in out if x["status"] == "OK"),
            "short": sum(1 for x in out if x["status"] == "SHORT"),
            "no_bom": sum(1 for x in out if x["status"] == "NOBOM"),
        },
    }


def _iso_week(day):
    """YYYY-MM-DD -> ISO 周标签 YYYY-Www；无效日期返回空。"""
    try:
        y, w, _ = datetime.date.fromisoformat(str(day)[:10]).isocalendar()
        return "%04d-W%02d" % (y, w)
    except (ValueError, TypeError):
        return ""


def _week_label(iso):
    """ISO 周标签 -> 周一~周日展示文本 MM/DD-MM/DD。"""
    try:
        y, w = str(iso).split("-W")
        mon = datetime.date.fromisocalendar(int(y), int(w), 1)
        sun = mon + datetime.timedelta(days=6)
        return "%02d/%02d-%02d/%02d" % (mon.month, mon.day, sun.month, sun.day)
    except (ValueError, TypeError):
        return ""


def _top_columns(totals, n):
    """差额明细列：超期/未填固定保留，其余优先取有差额的最近 n 个日期。"""
    keys = set(totals)
    out = []
    if "超期" in keys:
        out.append("超期")
    normal = sorted(k for k in keys if k not in ("超期", "未填")
                    and abs(totals.get(k, 0)) > 0.0001)
    if len(normal) < n:
        # 差额列不足时，用最近的无差额日期补齐（这样表头仍是连续的近期日期）
        rest = sorted(k for k in keys if k not in ("超期", "未填") and k not in normal)
        normal = rest[-(n - len(normal)):] + normal
    out.extend(normal[-n:])
    if "未填" in keys and abs(totals.get("未填", 0)) > 0.0001:
        out.append("未填")
    return out


@app.get("/api/mrp/{run_id}/bom")
def mrp_bom(run_id: str, q: str = "", date_field: str = "plan_start",
            order_days: int = Query(8, ge=1, le=30),
            forecast_weeks: int = Query(8, ge=1, le=30)):
    """BOM 视图：按 MRP 明细的层级/父件展开 BOM 树，逐零件给当前库存、
    订单合计差额、预示合计差额；订单差额按所选日期口径横向展开，预示差额按周汇总。
    口径：订单 = 发行号(so_code)非空；预示 = 发行号为空；差额 = 净需求(net_qty)。
    date_field=plan_start(计划开工，默认) | due_date(到货日) | order_due_date(订单取货日 DGETDATE，阶段104)；
    订单取货日取 mrp_detail.order_due_date，历史批次无值时回退到 due_date。"""
    field = ("due_date" if date_field == "due_date"
             else "order_due_date" if date_field == "order_due_date" else "plan_start")
    with store.tx() as con:
        details = store.rows(con, "SELECT * FROM mrp_detail WHERE run_id=?", (run_id,))
        # 工作中心与 MRP 明细分类同链路：route_gid → route_line → work_center。
        # 两张小快照表一次性装进内存映射，避免逐行 JOIN route_line（无索引时 8000 行全表扫描要 3.6 秒）。
        wc_by_gid = {r["gid"]: str(r["name"] or "")
                     for r in store.rows(con, "SELECT gid,name FROM work_center")}
        rl_wc_by_gid = {r["gid"]: r["wc_gid"]
                        for r in store.rows(con, "SELECT gid,wc_gid FROM route_line")}
        run = con.execute("SELECT params FROM mrp_run WHERE run_id=?", (run_id,)).fetchone()
        mid = ""
        if run:
            try:
                mid = json.loads(run["params"] or "{}").get("mid") or ""
            except (ValueError, TypeError):
                mid = ""
        batch = (con.execute("SELECT date_from,date_to FROM demand_batch WHERE mid=?", (mid,)).fetchone()
                 if mid else None)
        date_from = (batch["date_from"] if batch else "") or ""
        stock_uwm = {r["mrl_code"]: float(r["qty"] or 0)
                     for r in store.rows(con, "SELECT mrl_code,qty FROM stock_uwm")}
        # 阶段81：MES 列改读结存口径（MRP 扣库基准）；原视图值另存 stock_view 作对照。
        stock_mes = {r["mrl_gid"]: float(r["qty"] or 0)
                     for r in store.rows(con, "SELECT mrl_gid,qty FROM stock_balance")}
        stock_view = {r["mrl_gid"]: float(r["qty"] or 0)
                      for r in store.rows(con, "SELECT mrl_gid,qty FROM stock_view")}
        mats = {r["code"]: r for r in store.rows(con, "SELECT code,gid,safe_qty FROM material")}
        names = {r["code"]: r["name"] for r in store.rows(
            con, "SELECT code,MAX(name) name FROM material GROUP BY code")}

    # 逐 (层级,父件,零件) 聚合为一个 BOM 节点
    nodes = {}
    for d in details:
        key = (int(d["level"] or 0), str(d["parent_code"] or ""), str(d["inv_code"] or ""))
        nd = nodes.get(key)
        if nd is None:
            nd = {"key": key, "level": key[0], "parent": key[1], "code": key[2],
                  "item_type": str(d["item_type"] or ""), "due": str(d["due_date"] or ""),
                  "work_center": "",
                  "gross": 0.0, "stock_line": 0.0, "order_gap": 0.0, "forecast_gap": 0.0,
                  "order_cells": {}, "forecast_week_cells": {},
                  "lines": 0, "order_lines": 0, "forecast_lines": 0}
            nodes[key] = nd
        net = float(d["net_qty"] or 0)
        if not nd["work_center"]:
            nd["work_center"] = wc_by_gid.get(rl_wc_by_gid.get(str(d["route_gid"] or ""), ""), "")
        nd["gross"] += float(d["gross_qty"] or 0)
        nd["stock_line"] = max(nd["stock_line"], float(d["stock_qty"] or 0))
        nd["lines"] += 1
        day = str(d[field] or "")
        # 阶段104：按订单取货日汇总时，历史批次无 order_due_date 的行回退到 due_date
        if field == "order_due_date" and not day:
            day = str(d.get("due_date") or "")
        is_order = bool(str(d["so_code"] or "").strip())
        if is_order:
            nd["order_gap"] += net
            nd["order_lines"] += 1
            ckey = "超期" if (date_from and day and day < date_from) else (day or "未填")
            nd["order_cells"][ckey] = nd["order_cells"].get(ckey, 0.0) + net
        else:
            nd["forecast_gap"] += net
            nd["forecast_lines"] += 1
            ckey = _iso_week(day) or "未填"
            nd["forecast_week_cells"][ckey] = nd["forecast_week_cells"].get(ckey, 0.0) + net

    # 建树：子节点的父 = 上一层中编码等于 parent_code 的节点（取毛需求最大的那条路径）
    by_level_code = {}
    for key in nodes:
        by_level_code.setdefault((key[0], key[2]), []).append(key)
    parent_of, children = {}, {}
    for key, nd in nodes.items():
        level, pcode, _ = key
        if level == 0 or not pcode or pcode == "-1":
            continue
        cands = by_level_code.get((level - 1, pcode), [])
        if not cands:
            continue
        pk = max(cands, key=lambda k: nodes[k]["gross"])
        parent_of[key] = pk
        children.setdefault(pk, []).append(key)
    for k in children:
        children[k].sort(key=lambda x: (nodes[x]["code"], nodes[x]["due"]))

    # 搜索：命中节点 + 其全部祖先
    visible = None
    kw = (q or "").strip().lower()
    if kw:
        visible = set()
        for key, nd in nodes.items():
            if (kw in nd["code"].lower() or kw in (names.get(nd["code"]) or "").lower()
                    or kw in nd["parent"].lower() or kw in nd["work_center"].lower()):
                cur = key
                while cur is not None and cur not in visible:
                    visible.add(cur)
                    cur = parent_of.get(cur)

    order_totals = {}
    week_totals = {}
    for nd in nodes.values():
        for k, v in nd["order_cells"].items():
            order_totals[k] = order_totals.get(k, 0.0) + v
        for k, v in nd["forecast_week_cells"].items():
            week_totals[k] = week_totals.get(k, 0.0) + v
    order_cols = _top_columns(order_totals, order_days)
    week_cols = _top_columns(week_totals, forecast_weeks)

    def emit(key):
        nd = nodes[key]
        m = mats.get(nd["code"]) or {}
        gid = m.get("gid")
        # 三套库存并存展示（互不覆盖）：U8=UWM_STOCK 按编码；MES=结存口径(stock_balance, MRP扣库基准)；
        # 视图=UWM_BD_STOCK_VIEW 按 GID（旧口径对照）。
        u8 = stock_uwm.get(nd["code"])                 # U8 库存账；None 表示该编码在 U8 无账
        mes = stock_mes.get(gid, 0.0) if gid else 0.0  # MES 结存（MRP 扣库基准）
        view = stock_view.get(gid, 0.0) if gid else 0.0  # 旧视图值（对照）
        safe = float(m.get("safe_qty") or 0)
        cur = u8 if u8 is not None else mes             # 兼容旧字段：U8 优先，无账回退 MES
        pk = parent_of.get(key)
        return {
            "key": "|".join(map(str, key)), "level": nd["level"], "parent": nd["parent"],
            "parent_key": "|".join(map(str, pk)) if pk else "",
            "inv_code": nd["code"], "inv_name": names.get(nd["code"]) or "",
            "item_type": nd["item_type"], "work_center": nd["work_center"],
            "due": nd["due"], "lines": nd["lines"],
            "order_lines": nd["order_lines"], "forecast_lines": nd["forecast_lines"],
            "stock_u8": round(u8, 4) if u8 is not None else None,  # U8 库存（展示用对照值）
            "stock_mes": round(mes, 4),                            # MES 结存（MRP 扣库基准）
            "stock_view": round(view, 4),                          # 旧视图值（对照，扎帐前单据口径）
            "current_stock": round(cur, 4),                         # 兼容旧字段（=U8，无账时=MES结存）
            "safe_qty": round(safe, 4),
            "available": round(max(mes - safe, 0.0), 4),            # MRP 实际扣库：MES−安全库存
            "gross_qty": round(nd["gross"], 4), "stock_line": round(nd["stock_line"], 4),
            "order_gap": round(nd["order_gap"], 4), "forecast_gap": round(nd["forecast_gap"], 4),
            "gap_total": round(nd["order_gap"] + nd["forecast_gap"], 4),
            "order_cells": {k: round(v, 4) for k, v in nd["order_cells"].items()},
            "forecast_week_cells": {k: round(v, 4) for k, v in nd["forecast_week_cells"].items()},
            "has_children": bool(children.get(key)),
        }

    rows = []
    def walk(key):
        if visible is not None and key not in visible:
            return
        rows.append(emit(key))
        for ck in children.get(key, []):
            walk(ck)
    roots = [k for k in nodes if k not in parent_of]
    roots.sort(key=lambda k: (nodes[k]["code"], nodes[k]["due"]))
    for k in roots:
        walk(k)

    return {
        "run_id": run_id, "date_field": field, "date_from": date_from,
        "order_cols": order_cols, "week_cols": week_cols,
        "week_labels": {w: _week_label(w) for w in week_cols},
        "rows": rows,
        "totals": {
            "order_gap": round(sum(n["order_gap"] for n in nodes.values()), 4),
            "forecast_gap": round(sum(n["forecast_gap"] for n in nodes.values()), 4),
            "gap_total": round(sum(n["order_gap"] + n["forecast_gap"] for n in nodes.values()), 4),
        },
        "counts": {
            "parts": len(nodes), "shown": len(rows),
            "order_lines": sum(n["order_lines"] for n in nodes.values()),
            "forecast_lines": sum(n["forecast_lines"] for n in nodes.values()),
            "detail_lines": len(details),
        },
    }


@app.get("/api/mrp/{run_id}/audit")
def mrp_audit(run_id: str):
    """独立复算对账：不调用 MRP 算法，重新推导并与落库结果逐字段比对。"""
    with store.tx() as con:
        return audit.audit_run(con, run_id)


@app.get("/api/calendar-plan/schemes")
def calendar_schemes():
    """出勤方案列表（供排程/负荷页选择方案；公开可读）。labels=自定义显示名映射。"""
    plan = config.load_calendar_plan()
    ss = shiftcal.available_schemes(plan)
    return {"schemes": ss, "active": str(plan.get("active_scheme") or "方案1"),
            "labels": config.scheme_labels(plan),
            "mode": "scheme" if ss else "single"}


@app.post("/api/calendar-plan/schemes/labels")
def calendar_scheme_labels(payload: dict = Body(default={}),
                           x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """保存方案自定义名称（默认免密，可在后台关闭）；内部 key 不变，仅改显示名。"""
    _check_cal_write(x_admin_token)
    labels = payload.get("labels") if isinstance(payload.get("labels"), dict) else payload
    try:
        return {"ok": True, "labels": config.save_scheme_labels(labels)}
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@app.post("/api/aps/run")
def run_aps(req: ApsReq):
    with store.tx() as con:
        rid, tasks, issues = engine.Planner(con).run_aps(req.mrp_run_id, req.limit, req.scheme)
    return {"run_id": rid, "tasks": tasks, "issues": issues}


@app.get("/api/aps/runs")
def aps_runs():
    """APS 方案列表：每行带来源 MRP 批次、异常数。"""
    with store.tx() as con:
        rows = store.rows(con, "SELECT * FROM aps_run ORDER BY created_at DESC LIMIT 50")
        out = []
        for r in rows:
            d = dict(r)
            d["issue_count"] = con.execute(
                "SELECT COUNT(*) FROM issue WHERE run_id=?", (d["run_id"],)).fetchone()[0]
            out.append(d)
        return out


@app.get("/api/aps/{run_id}/tasks")
def aps_tasks(run_id: str, limit: int = Query(500, le=10000)):
    with store.tx() as con:
        rows = store.rows(con, "SELECT * FROM aps_task WHERE run_id=? ORDER BY equip_code,plan_start LIMIT ?", (run_id, limit))
    # 工艺按当前配置实时分类：改一次参数，历史方案也立即按新规则展示（无需重跑 APS）
    cfg = config.load_process_types()
    for r in rows:
        p = config.classify_process(cfg, r.get("area_name"), r.get("work_center_name"), r.get("op_name"))
        r["process_type"] = p["key"]
        r["process_label"] = p["label"]
        r["process_color"] = p["color"]
        r["process_params"] = p["params"]
    return rows


@app.delete("/api/mrp/{run_id}")
def delete_mrp(run_id: str):
    """删除单个 MRP 批次：级联其明细、异常，以及基于它的 APS 方案（含任务）。"""
    with store.tx() as con:
        aps_ids = [r[0] for r in con.execute("SELECT run_id FROM aps_run WHERE mrp_run_id=?", (run_id,))]
        d = con.execute("DELETE FROM mrp_detail WHERE run_id=?", (run_id,)).rowcount
        for aid in aps_ids:
            con.execute("DELETE FROM aps_task WHERE run_id=?", (aid,))
        a = con.execute("DELETE FROM aps_run WHERE mrp_run_id=?", (run_id,)).rowcount
        i = con.execute("DELETE FROM issue WHERE run_id=?", (run_id,)).rowcount
        con.execute("DELETE FROM mrp_run WHERE run_id=?", (run_id,))
    return {"ok": True, "run_id": run_id, "mrp_detail": d, "aps_plans": a, "issues": i}


@app.delete("/api/aps/{run_id}")
def delete_aps(run_id: str):
    """删除单个 APS 方案：级联其任务与异常。"""
    with store.tx() as con:
        t = con.execute("DELETE FROM aps_task WHERE run_id=?", (run_id,)).rowcount
        i = con.execute("DELETE FROM issue WHERE run_id=?", (run_id,)).rowcount
        con.execute("DELETE FROM aps_run WHERE run_id=?", (run_id,))
    return {"ok": True, "run_id": run_id, "tasks": t, "issues": i}


@app.delete("/api/calc/all")
def clear_calc():
    """清空全部计算结果（MRP/APS/异常），保留 MES 快照与字段映射配置。"""
    with store.tx() as con:
        out = {}
        for table in ("mrp_detail", "mrp_run", "aps_task", "aps_run", "issue"):
            out[table] = con.execute(f"DELETE FROM {table}").rowcount
    return {"ok": True, "deleted": out}


@app.get("/api/gantt/{run_id}")
def gantt(run_id: str, limit: int = Query(1000, le=10000)):
    with store.tx() as con:
        tasks = store.rows(
            con,
            """SELECT work_cell,equip_code,inv_code,op_code,op_name,op_seq,inv_name,
               area_name,work_center_name,so_type,plan_start,plan_end,qty,status,warning
               FROM aps_task WHERE run_id=? ORDER BY work_cell,plan_start LIMIT ?""",
            (run_id, limit),
        )
    cfg = config.load_process_types()
    groups = {}
    for t in tasks:
        key = t["work_cell"] or ("未分配工位-" + (t["op_code"] or "")[:12])
        p = config.classify_process(cfg, t.get("area_name"), t.get("work_center_name"), t.get("op_name"))
        groups.setdefault(key, []).append({
            "from": t["plan_start"], "to": t["plan_end"],
            "label": t["inv_code"], "part_no": t["inv_name"] or "",
            "op_seq": t["op_seq"], "op": t["op_code"], "qty": t["qty"],
            "so_type": t.get("so_type") or 1,
            "status": t["status"], "warning": t["warning"],
            "process_type": p["key"], "process_label": p["label"], "process_color": p["color"],
        })
    return [{"name": k, "values": v} for k, v in groups.items()]


# ---------------- 第一步独立包装计划（不进 MRP / APS） ----------------

@app.get("/api/packaging/capacity")
def packaging_capacity():
    """包装班出勤/人员参数（前台公开读取，不需后台密码）；阶段49按包装方式分组返回。"""
    params, _ = packaging._pk_params()
    cap = dict(params.get("capacity") or {})
    by_mode = {}
    # 阶段77：出勤班组清单（供包装方式关联，读取班次时段/单双班/出勤日历）
    teams = []
    try:
        cfg = config.load_calendar_plan()
        # 方案版（阶段83）：班组挂在 schemes[方案N].shops 下，必须按方案取单套配置；
        # 否则顶层无 shops，班组列表为空、下拉只剩「不关联」而无法选择。
        plan = shiftcal.plan_for_scheme(cfg, cfg.get("active_scheme"))
        for shop in shiftcal.shop_list(plan):
            for t in shiftcal.teams_of(shop):
                nm = str(t.get("name") or "").strip()
                if nm and nm not in [x["name"] for x in teams]:
                    teams.append({"name": nm, "shop": str(shop.get("name") or "")})
    except Exception:
        teams = []
    for m in packaging.pack_modes(params):
        c = dict(cap)
        c.update((cap.get("by_mode") or {}).get(m) or {})
        cal = workcal.resolve_config(cap, m)
        by_mode[m] = {"enabled": bool(c.get("enabled", True)),
                      "shift_hours": float(c.get("shift_hours") or 8),
                      "shift_mode": str(c.get("shift_mode") or "SINGLE").upper(),
                      "std_manning": int(float(c.get("std_manning") or 10)),
                      "start_time": str(c.get("start_time") or "08:00"),
                      "team": str(c.get("team") or "").strip(),
                      "calendar": cal,
                      "calendar_raw": dict(((cap.get("by_mode") or {}).get(m) or {}).get("calendar") or {})}
    return {"teams": teams, "shift_hours": float(cap.get("shift_hours") or 8),
            "shift_mode": str(cap.get("shift_mode") or "SINGLE").upper(),
            "std_manning": int(float(cap.get("std_manning") or 10)),
            "start_time": str(cap.get("start_time") or "08:00"),
            "enabled": bool(cap.get("enabled", True)),
            "calendar": workcal.resolve_config(cap),
            "calendar_raw": dict(cap.get("calendar") or {}),
            "modes": list(by_mode), "by_mode": by_mode,
            "exclude_forecast": bool(params.get("exclude_forecast", True)),
            "finish_ahead_days": int(float(params.get("finish_ahead_days", 2) or 0)),
            "pack_lead_days": config.pack_lead_days(),
            "pack_workdays_max": config.pack_workdays_max(),
            # 阶段94：MRP 顶层计划开工按「未发数量×单件工时」倒推的参数
            "mrp_top_worktime": config.mrp_top_worktime(),
            "top_workday_hours": config.top_workday_hours(),
            "top_worktime_max_days": config.top_worktime_max_days()}


@app.post("/api/packaging/capacity")
def packaging_capacity_save(payload: dict = Body(default={})):
    """前台公开保存出勤/人员参数（仅这三个字段，不需后台密码）；保存后需重新生成包装计划。"""
    try:
        cap = config.save_pack_capacity(payload or {})
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    params, _ = packaging._pk_params()
    return {"ok": True, "capacity": packaging_capacity(),
            "exclude_forecast": bool(params.get("exclude_forecast", True))}


@app.post("/api/packaging/generate")
def packaging_generate(payload: dict = Body(default={})):
    mid = str((payload or {}).get("mid") or "").strip() or None
    try:
        with store.tx() as con:
            return packaging.generate(con, mid)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@app.get("/api/packaging/runs")
def packaging_runs():
    with store.tx() as con:
        return store.rows(con, "SELECT * FROM pack_run ORDER BY created_at DESC LIMIT 50")


@app.get("/api/packaging/by-mid/{mid}")
def packaging_by_mid(mid: str):
    with store.tx() as con:
        r = con.execute("SELECT * FROM pack_run WHERE mid=? ORDER BY created_at DESC LIMIT 1", (mid,)).fetchone()
        return dict(r) if r else None


@app.get("/api/packaging/{run_id}/tasks")
def packaging_tasks(run_id: str, limit: int = Query(1000, le=10000)):
    with store.tx() as con:
        return store.rows(con, "SELECT * FROM pack_task WHERE run_id=? ORDER BY pack_type,inv_code,so_code LIMIT ?",
                          (run_id, limit))


@app.get("/api/packaging/{run_id}/export")
def packaging_export(run_id: str, fmt: str = "csv"):
    with store.tx() as con:
        rows = store.rows(con, "SELECT * FROM pack_task WHERE run_id=? ORDER BY pack_type,inv_code,so_code", (run_id,))
    cols = [("so_code", "发行号"), ("so_type", "订单类型(1正式/2预示)"), ("inv_code", "物料编码"), ("inv_name", "零件号"),
            ("cus_name", "客户"), ("sxd_name", "仕向地"), ("bzfs", "货流BZFS"),
            ("pack_type", "包装类型"), ("pack_mode", "包装方式"), ("pack_child_code", "包装子件编码"),
            ("pack_child_name", "包装子件名称"), ("order_qty", "订单数量"), ("done_qty", "已完工数量"),
            ("pack_qty", "待包装数量"), ("spec_sph", "工时(分/件)"), ("spec_py", "配员"),
            ("beat", "节拍(秒)"), ("capacity", "产能(件/小时)"), ("hours", "工时合计(小时)"),
            ("need_people", "占用人数"), ("due_date", "物流取货日期"),
            ("latest_finish", "最迟完工(N-2)"), ("latest_start", "最迟启动生产"),
            ("plan_start", "计划开工"), ("plan_end", "计划完工"),
            ("late", "超期(1是)"), ("late_start", "晚于最迟(1是)"),
            ("child_stock_qty", "分件可用"), ("child_short_qty", "分件缺口"),
            ("pack_delay", "计划延后(1是)"), ("adjust", "让位调整(1是)"),
            ("over_cap", "超配员(1是)"),
            ("resource", "包装资源"), ("spec_source", "工时来源"), ("note", "说明"), ("warn", "预警")]
    if fmt == "xlsx":
        return _xlsx_response(rows, cols, "pack_" + str(run_id)[:16] + ".xlsx", row_style_fn=_pack_row_style)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([x[1] for x in cols])
    for r in rows:
        w.writerow([r.get(x[0]) for x in cols])
    return Response(content="\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="pack_{run_id[:16]}.csv"'})


@app.delete("/api/packaging/{run_id}")
def packaging_delete(run_id: str):
    with store.tx() as con:
        n = con.execute("DELETE FROM pack_task WHERE run_id=?", (run_id,)).rowcount
        con.execute("DELETE FROM pack_run WHERE run_id=?", (run_id,))
    return {"ok": True, "tasks": n}


# ---------------- 负荷分析 / 缺件提醒（阶段 48，只读已算结果） ----------------

@app.get("/api/analysis/runs")
def analysis_runs():
    """各来源最近一次可依据的计划批次，供右键生成汇总负荷表时选择。"""
    with store.tx() as con:
        return analysis.available_runs(con)


@app.get("/api/analysis/load")
def analysis_load(source: str = "AUTO", granularity: str = "day",
                  group_by: str = "", run_id: str = ""):
    """依据已算的计划生成汇总负荷表：APS/MRP/包装 × 日/周/月 × 分组维度。"""
    with store.tx() as con:
        return analysis.load_summary(con, source, granularity, group_by, run_id)


@app.get("/api/analysis/shortage")
def analysis_shortage(days: int = Query(7, ge=1, le=90), run_id: str = "",
                      include_forecast: bool = False):
    """最近 N 天需生产零件的子件缺口（来自最近/指定 MRP 批次，不重算）。"""
    with store.tx() as con:
        return analysis.shortage(con, days, run_id, include_forecast)


@app.get("/api/analysis/shortage/export")
def analysis_shortage_export(days: int = Query(7, ge=1, le=90), run_id: str = "",
                             include_forecast: bool = False, fmt: str = "csv"):
    with store.tx() as con:
        d = analysis.shortage(con, days, run_id, include_forecast)
    cols = [("inv_code", "缺件物料编码"), ("inv_name", "缺件名称"), ("shop", "车间"), ("net_qty", "缺口数量"),
            ("gross_qty", "毛需求"), ("stock_qty", "可用库存"), ("early_due", "最早需求日"),
            ("rows", "缺口行数"), ("so_count", "涉及订单数"), ("prod_text", "需生产零件"),
            ("item_type", "物料类型"), ("lead_days", "提前期(天)"), ("level", "BOM层级"),
            ("importer", "进口商")]
    if fmt == "xlsx":
        return _xlsx_response(d.get("items") or [], cols, "shortage_%dd.xlsx" % days)
    return _csv_response(d.get("items") or [], cols, "shortage_%dd.csv" % days)


@app.get("/api/issues/{run_id}")
def issues(run_id: str, limit: int = Query(500, le=5000)):
    with store.tx() as con:
        return store.rows(con, "SELECT * FROM issue WHERE run_id=? LIMIT ?", (run_id, limit))


@app.get("/")
def index():
    return FileResponse(os.path.join(config.STATIC_DIR, "index.html"))


@app.get("/api/config")
def get_config():
    return {
        "shift_hours": config.SHIFT_HOURS, "shifts": config.SHIFTS_PER_DAY,
        "efficiency": config.EFFICIENCY, "max_bom_level": config.MAX_BOM_LEVEL,
        "cycle_time_unit": config.CYCLE_TIME_UNIT, "default_sph": config.DEFAULT_SPH,
    }


# ---------------- 后台配置（密码保护） ----------------

@app.post("/api/admin/login")
def admin_login(payload: dict = Body(...)):
    if not config.admin_verify(str(payload.get("password") or "")):
        raise HTTPException(status_code=401, detail="后台密码错误")
    token = secrets.token_urlsafe(24)
    _ADMIN_TOKENS[token] = time.time() + config.ADMIN_TOKEN_SECONDS
    return {"ok": True, "token": token, "expires_in": config.ADMIN_TOKEN_SECONDS}


@app.post("/api/view/enter")
def view_enter():
    """浏览模式免密入口：发放只读+异常可写的临时令牌（仅供 /calendar?view=1 使用）。"""
    token = secrets.token_urlsafe(24)
    _VIEWER_TOKENS[token] = time.time() + config.ADMIN_TOKEN_SECONDS
    return {"ok": True, "token": token, "mode": "viewer", "expires_in": config.ADMIN_TOKEN_SECONDS}


@app.post("/api/view/readonly/enter")
def view_readonly_enter():
    """主页面只读浏览入口（/?view=1）：免密领取只读令牌，只能查看和导出，所有写接口 403。"""
    token = secrets.token_urlsafe(24)
    _READONLY_TOKENS[token] = time.time() + _READONLY_SECONDS
    return {"ok": True, "token": token, "mode": "readonly", "expires_in": _READONLY_SECONDS}


@app.get("/api/admin/check")
def admin_check(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return {"ok": True}


@app.post("/api/admin/logout")
def admin_logout(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    _ADMIN_TOKENS.pop(x_admin_token, None)
    return {"ok": True}


@app.post("/api/admin/password")
def admin_password(payload: dict = Body(...),
                   x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    if not config.admin_verify(str(payload.get("old") or "")):
        raise HTTPException(status_code=400, detail="原密码错误")
    config.admin_set_password(str(payload.get("new") or ""))
    _ADMIN_TOKENS.clear()
    return {"ok": True, "note": "密码已修改，请重新登录"}


@app.get("/api/admin/server")
def admin_server_get(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return {"values": config.load_server(), "file": config.SERVER_FILE,
            "restart_keys": ["API_HOST", "API_PORT"],
            "note": "MES 连接 / JDK / JDBC 保存后立即生效；API 监听地址/端口需重启服务"}


@app.post("/api/admin/server")
def admin_server_post(payload: dict = Body(...),
                      x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    config.save_server(values)
    ora.clear_cache()
    restart = any(k in values for k in ("API_HOST", "API_PORT"))
    return {"ok": True, "values": config.load_server(), "restart_required": restart}


@app.get("/api/admin/auto-sync")
def admin_auto_sync_get(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return {"values": config.load_auto_sync(), "status": autosync.status(),
            "file": config.AUTO_SYNC_FILE,
            "note": "每天按设定时间自动从 MES 只读刷新快照；默认不清空需求批次，日期留空沿用上次同步范围"}


@app.post("/api/admin/auto-sync")
def admin_auto_sync_post(payload: dict = Body(...),
                         x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    try:
        cfg = config.save_auto_sync(values)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return {"ok": True, "values": cfg, "status": autosync.status(),
            "note": "已保存，下一轮调度自动读取新配置，无需重启服务"}


# ---------------- 字段映射配置（需后台密码；无需改源码即可换表/换字段） ----------------

@app.get("/api/mapping")
def get_mapping(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    m = mapping.load()
    return {
        "file": config.MAPPING_FILE,
        "default": config.MAPPING_DEFAULT_FILE,
        "updated_at": m.get("updated_at"),
        "mapping": m,
        "order": list(store.SNAPSHOT_TABLES),
    }


@app.post("/api/mapping")
def post_mapping(payload: dict = Body(...),
                 x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    try:
        path = mapping.save(payload)
    except mapping.MappingError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    return {"ok": True, "file": path, "updated_at": mapping.load().get("updated_at")}


@app.post("/api/mapping/reset")
def reset_mapping(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    mapping.reset()
    return {"ok": True, "mapping": mapping.load()}


@app.post("/api/mapping/preview")
def preview_mapping(payload: dict = Body(...),
                    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """只生成 SQL，不执行。用于改字段后先确认取数语句。"""
    _check_admin(x_admin_token)
    start = payload.get("start") or "2026-01-01"
    end = payload.get("end") or "2026-03-01"
    spec = payload.get("mapping") or mapping.load()
    try:
        qs = mapping.build_queries(start, end, spec)
    except Exception as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    return [{"table": t, "columns": list(c), "sql": s} for t, (c, s) in qs.items()]


# ---------------- MRP 分类配置（需后台密码；改分类不改源码） ----------------

@app.get("/api/plan-categories")
def get_plan_categories(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    cfg = config.load_plan_categories()
    return {"file": config.PLAN_CATEGORIES_FILE,
            "default": config.PLAN_CATEGORIES_DEFAULT_FILE,
            "updated_at": cfg.get("updated_at"), "config": cfg}


@app.post("/api/plan-categories")
def post_plan_categories(payload: dict = Body(...),
                         x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    try:
        path = config.save_plan_categories(payload)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except OSError as ex:
        raise HTTPException(status_code=500, detail="保存失败: " + str(ex))
    return {"ok": True, "file": path, "updated_at": config.load_plan_categories().get("updated_at"),
            "note": "分类规则已保存，立即生效（无需重启）"}


@app.post("/api/plan-categories/reset")
def reset_plan_categories(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return {"ok": True, "config": config.reset_plan_categories(),
            "note": "已恢复默认分类规则，立即生效"}


# ---------------- 工艺区分 + 排产限制参数（GET 公开用于图例；写操作需后台密码） ----------------

@app.get("/api/process-types")
def get_process_types():
    cfg = config.load_process_types()
    return {"file": config.PROCESS_TYPES_FILE, "default": config.PROCESS_TYPES_DEFAULT_FILE,
            "updated_at": cfg.get("updated_at"), "config": cfg}


@app.post("/api/process-types")
def post_process_types(payload: dict = Body(...),
                       x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    try:
        path = config.save_process_types(payload)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except OSError as ex:
        raise HTTPException(status_code=500, detail="保存失败: " + str(ex))
    return {"ok": True, "file": path, "updated_at": config.load_process_types().get("updated_at"),
            "note": "工艺规则与参数已保存，任务/甘特立即按新规则展示；限制参数在下次排程时读取"}


@app.post("/api/process-types/reset")
def reset_process_types(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return {"ok": True, "config": config.reset_process_types(), "note": "已恢复默认工艺规则与参数"}


@app.get("/api/meta/tables")
def meta_tables(keyword: str = "",
                x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    try:
        return {"tables": ora.tables(keyword)}
    except Exception as ex:
        raise HTTPException(status_code=500, detail=str(ex))


@app.get("/api/meta/fields")
def meta_fields(table: str,
                x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    try:
        return {"table": table, "fields": ora.fields(table)}
    except Exception as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@app.get("/api/meta/all-fields")
def meta_all_fields(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    try:
        return ora.all_fields()
    except Exception as ex:
        raise HTTPException(status_code=500, detail=str(ex))


# ---------------- 出勤日历（独立页面 + 配置/预览接口） ----------------

@app.get("/calendar")
def calendar_page():
    return FileResponse(os.path.join(config.STATIC_DIR, "calendar.html"))


@app.get("/api/calendar/auth")
def calendar_auth():
    """出勤页启动探测：告诉前端当前是否免密（公开接口，不含任何敏感信息）。"""
    return {"no_auth": config.calendar_no_auth()}


@app.get("/api/calendar-plan")
def get_calendar_plan(month: Optional[str] = Query(None),
                      scheme: Optional[str] = Query(None),
                      x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """读出勤日历配置。
    方案版：config 字段返回 ?scheme= 指定方案（默认 active_scheme），并附 schemes 列表；
    月度版（废弃兼容）/老单套：沿用 ?month= 逻辑。
    """
    _check_cal_read(x_admin_token)
    cfg = config.load_calendar_plan()
    out = {"file": config.CALENDAR_PLAN_FILE,
           "default": config.CALENDAR_PLAN_DEFAULT_FILE,
           "updated_at": cfg.get("updated_at")}
    ss = shiftcal.available_schemes(cfg)
    if ss:
        out["schemes"] = ss
        out["active_scheme"] = str(cfg.get("active_scheme") or "方案1")
        out["labels"] = config.scheme_labels(cfg)
        key = scheme or out["active_scheme"]
        out["scheme"] = key
        out["config"] = shiftcal.plan_for_scheme(cfg, key)
        out["months"] = []   # 兼容旧前端字段
        out["active_month"] = ""
        out["month"] = ""
        return out
    months = cfg.get("months")
    if isinstance(months, dict) and months:
        out["schemes"] = []
        out["active_scheme"] = ""
        out["months"] = sorted(months.keys())
        out["active_month"] = cfg.get("active_month") or (out["months"][0] if out["months"] else "")
        key = month or out["active_month"]
        out["month"] = key
        out["config"] = months.get(key) if isinstance(months.get(key), dict) else {}
    else:
        out["schemes"] = []
        out["active_scheme"] = ""
        out["months"] = []
        out["active_month"] = ""
        out["month"] = ""
        out["config"] = cfg
    return out


@app.post("/api/calendar-plan")
def post_calendar_plan(payload: dict = Body(...),
                       month: Optional[str] = Query(None),
                       scheme: Optional[str] = Query(None),
                       copy_from: Optional[str] = Query(None),
                       x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """保存出勤日历配置。
    - 方案版：?scheme=方案N + 裸单套配置 → 存到 schemes[方案N]；整包含 schemes → 全量保存；
      ?scheme=方案N&copy_from=方案M → 从 M 复制到 N。
    - 月度版（废弃兼容）/老单套：沿用 ?month= / copy_from 逻辑。
    """
    _check_cal_write(x_admin_token)
    try:
        cfg = config.load_calendar_plan()
        ss = cfg.get("schemes")
        # 方案版优先
        if isinstance(ss, dict) and ss:
            if copy_from and scheme:
                base = ss.get(copy_from) or shiftcal.plan_for_scheme(cfg, copy_from)
                cfg["schemes"][str(scheme)] = dict(base)
                cfg["active_scheme"] = str(scheme)
                path = config.save_calendar_plan(cfg)
            elif isinstance(payload.get("schemes"), dict):
                path = config.save_calendar_plan(payload)
            elif scheme:
                path = config.save_calendar_plan(payload, scheme=scheme)
            else:
                # 未带 scheme：用 active_scheme（兼容老前端裸提交）
                path = config.save_calendar_plan(payload, scheme=cfg.get("active_scheme"))
        else:
            months = cfg.get("months")
            # 情形 A：显式带 config + month 的月度保存
            if isinstance(payload.get("config"), dict) and month:
                if not isinstance(months, dict):
                    months = {}
                months[str(month)] = payload["config"]
                cfg["months"] = months
                cfg["active_month"] = str(payload.get("active_month") or month)
                path = config.save_calendar_plan(cfg)
            # 情形 B：新建月份（从 copy_from 复制）
            elif copy_from and month:
                if not isinstance(months, dict):
                    months = {}
                base = months.get(copy_from) or {k: v for k, v in cfg.items()
                                                 if k not in ("months", "active_month", "updated_at")}
                months[str(month)] = dict(base)
                cfg["months"] = months
                cfg["active_month"] = str(month)
                path = config.save_calendar_plan(cfg)
            else:
                path = config.save_calendar_plan(payload)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except OSError as ex:
        raise HTTPException(status_code=500, detail="保存失败: " + str(ex))
    return {"ok": True, "file": path,
            "updated_at": config.load_calendar_plan().get("updated_at")}


@app.post("/api/calendar-plan/reset")
def reset_calendar_plan(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_cal_write(x_admin_token)
    return {"ok": True, "config": config.reset_calendar_plan(),
            "note": "已恢复默认出勤日历"}


@app.get("/api/calendar-plan/options")
def calendar_options(scheme: Optional[str] = Query(None),
                     x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """车间勾选用：区域 + 工作中心清单（只读本地快照）。"""
    _check_cal_read(x_admin_token)
    with store.tx() as con:
        # areas 带 gid/pid：pid 是父区域 GID，供前端勾选父区域时展开包含子区域的工作中心
        areas = store.rows(con, "SELECT gid,pid,code,name FROM location ORDER BY code,name")
        # 带出工作中心所属区域（work_center.location_gid = location.gid），供前端按区域级联过滤
        centers = store.rows(con, """SELECT wc.code, wc.name, wc.location_gid,
                                    wc.class_flag, l.name AS area_name
                             FROM work_center wc
                             LEFT JOIN location l ON l.gid = wc.location_gid
                             ORDER BY l.name, wc.name""")
        # PMBF_WORK_CELL 工位清单（阶段 73：工位异常的对象是工位，不是工作中心）
        # 带所属工作中心名称，供前端「先筛生产线类型工作中心 → 再选工位」级联；
        # class_flag=0 + 分类 CODE='PRODUCT_LINE' 即用户口径的「生产线类型」。
        work_cells = store.rows(con, """SELECT c.gid, c.code, c.name,
                                       c.work_center_gid, wc.name AS work_center_name,
                                       wc.class_flag
                                FROM work_cell c
                                LEFT JOIN work_center wc ON wc.gid = c.work_center_gid
                                ORDER BY wc.name, c.code, c.name""")
        # 考勤班组清单（只读本地快照），供车间添加班组时从考勤库选
        try:
            groups = [dict(r) for r in store.rows(
                con, "SELECT group_name FROM att_group WHERE group_name IS NOT NULL ORDER BY group_name")]
        except Exception:
            groups = []
        # 模具清单（异常日历按模具维护时供选择；只读本地快照）
        # 用户口径：GID 看不懂，必须显示「模具编号 + 模具名称 + 零件号 + 零件名称」。
        # 编号/名称来自 URM_RS_BASE（mapping.json 的 mold_code/mold_name 映射）；
        # 必须在 with 块内查询：tx() 退出时会关闭连接，块外用 con 查询会被吞成空列表。
        molds = []
        try:
            molds = store.rows(con, """SELECT m.mold_gid,
                                      MAX(m.mold_code) AS mold_code, MAX(m.mold_name) AS mold_name,
                                      COUNT(*) AS mat_cnt,
                                      SUBSTR(GROUP_CONCAT(DISTINCT mt.code),1,120) AS mat_codes,
                                      SUBSTR(GROUP_CONCAT(DISTINCT mt.name),1,120) AS mat_names
                               FROM mold m LEFT JOIN material mt ON mt.gid = m.inv_gid
                               GROUP BY m.mold_gid HAVING COUNT(*)>0
                               ORDER BY CASE WHEN m.mold_code IS NULL OR m.mold_code='' THEN 1 ELSE 0 END,
                                        mold_code, m.mold_gid LIMIT 6000""")
        except Exception:
            molds = []
    # 当前方案的班次清单（供车间挂班次下拉）；同时返回方案列表供前端切换
    cfg = config.load_calendar_plan()
    mcfg = shiftcal.plan_for_scheme(cfg, scheme)
    shifts = [dict(s) for s in (mcfg.get("shifts") or []) if isinstance(s, dict)]
    return {"areas": [dict(r) for r in areas], "work_centers": [dict(r) for r in centers],
            "work_cells": [dict(r) for r in work_cells],
            "att_groups": groups, "shifts": shifts,
            "schemes": shiftcal.available_schemes(cfg),
            "active_scheme": str(cfg.get("active_scheme") or "方案1"),
            "molds": [dict(r) for r in molds]}


@app.get("/api/calendar-plan/preview")
def calendar_preview(date: str = Query(...),
                     shop: Optional[str] = Query(None),
                     team: Optional[str] = Query(None),
                     scheme: Optional[str] = Query(None),
                     x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """预览某天在总日历/某车间/某班组下的出勤时段与休息空档。"""
    _check_cal_read(x_admin_token)
    import datetime as _dt
    try:
        day = _dt.date.fromisoformat(str(date)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    cfg = config.load_calendar_plan()
    plan = shiftcal.plan_for_date(cfg, day, scheme)   # 按「方案+日期」取配置
    target = None
    if shop:
        for s in shiftcal.shop_list(plan):
            if str(s.get("name")) == shop:
                target = s
                break
        if target is None:
            raise HTTPException(status_code=400, detail="车间不存在: " + shop)
    if team and target is not None:
        # 阶段 68：班组可单独配班制/挂班次/时段；出勤日仍继承车间
        hit = next((t for t in shiftcal.teams_of(target)
                    if str(t.get("name") or "") == team), None)
        if hit is None:
            raise HTTPException(status_code=400, detail="车间 %s 下无班组 %s" % (shop, team))
        cal = shiftcal.team_calendar(plan, target, hit)
        cal["shop_name"] = str(target.get("name") or "") + " / " + team + "（班组出勤）"
    else:
        cal = shiftcal.shop_calendar(plan, target)
    return shiftcal.preview_day(day, cal)


# ---------------- 异常日历（模具维修 / 工位异常期间禁排） ----------------

@app.get("/api/exception-calendar")
def get_exception_calendar(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_cal_read(x_admin_token)
    cfg = config.load_exception_calendar()
    return {"file": config.EXCEPTION_CALENDAR_FILE, "default": config.EXCEPTION_CALENDAR_DEFAULT_FILE,
            "updated_at": cfg.get("updated_at"), "note": cfg.get("note") or "",
            "records": cfg.get("records") or [], "summary": excal.summary(cfg)}


@app.post("/api/exception-calendar")
def post_exception_calendar(payload: dict = Body(...),
                            x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """整表保存异常日历（页面【保存】调用）。"""
    _check_cal_exception_write(x_admin_token)
    try:
        path = config.save_exception_calendar(payload)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    except OSError as ex:
        raise HTTPException(status_code=500, detail="保存失败: " + str(ex))
    return {"ok": True, "file": path, "updated_at": config.load_exception_calendar().get("updated_at")}


@app.post("/api/exception-calendar/reset")
def reset_exception_calendar(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_cal_write(x_admin_token)
    return {"ok": True, "config": config.reset_exception_calendar()}


@app.get("/api/exception-calendar/options")
def exception_calendar_options(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """异常日历下拉：模具 GID（带关联物料）+ 工作中心。复用出勤日历 options 的快照查询。"""
    _check_cal_read(x_admin_token)
    return calendar_options(None, x_admin_token)


@app.post("/api/exception-calendar/import")
def import_exception_calendar(payload: dict = Body(...),
                              x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """【对接其他系统预留】外部系统推送异常记录，幂等合并，不覆盖手工记录。

    请求体：{records:[{type,target,wc?,from,to,reason,external_ref}], source:'external', replace:false}
    - type=MOLD: target=模具GID；type=WC: target=PMBF_WORK_CELL 工位 NAME，wc=所属工作中心名（可选）
    - 幂等键：type + target + from + to + external_ref；重复推送只更新 reason/updated_at。
    - replace=true 时仅替换 source=external 的记录，手工记录始终保留。
    - 契约固定：后期对接只替换本函数内部实现，前端与配置结构无需改。
    """
    _check_cal_write(x_admin_token)
    incoming = payload.get("records")
    if not isinstance(incoming, list):
        raise HTTPException(status_code=400, detail="records 必须是数组")
    cfg = config.load_exception_calendar()
    cur = cfg.get("records") or []
    key = lambda r: (str(r.get("type") or "").upper(), str(r.get("target") or "").strip(),
                     str(r.get("from") or ""), str(r.get("to") or ""),
                     str(r.get("external_ref") or ""))
    if payload.get("replace"):
        cur = [r for r in cur if str(r.get("source") or "manual").lower() != "external"]
    index = {key(r): r for r in cur}
    added = updated = 0
    for r in incoming:
        if not isinstance(r, dict):
            continue
        item = {"id": str(r.get("id") or ""),
                "type": str(r.get("type") or "").upper(),
                "target": str(r.get("target") or "").strip(),
                "wc": str(r.get("wc") or "").strip(),   # 工位异常所属工作中心（仅展示/筛选用）
                "from": str(r.get("from") or ""), "to": str(r.get("to") or ""),
                "reason": str(r.get("reason") or ""),
                "source": "external", "external_ref": str(r.get("external_ref") or "")}
        k = key(item)
        if k in index:
            index[k].update({"reason": item["reason"], "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            updated += 1
        else:
            cur.append(item)
            index[k] = item
            added += 1
    cfg["records"] = cur
    try:
        path = config.save_exception_calendar(cfg)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    return {"ok": True, "file": path, "added": added, "updated": updated,
            "total": len(cur), "summary": excal.summary(cfg)}


# ---------------- 自动派单（接口预留，算法规划中，见 docs/规划-自动派单.md） ----------------
# 契约固定：本期只读返回空、写返回 501；实现期只替换内部逻辑，前端无需改接口。

_DISPATCH_PLANNING = {
    "ok": False, "status": "PLANNING",
    "message": "派单算法规划中，接口已预留（详见 docs/规划-自动派单.md）",
}


@app.post("/api/dispatch/generate")
def dispatch_generate(payload: dict = Body(...)):
    """按 APS 批次生成派单。规划中：返回 501，契约固定。"""
    return JSONResponse(status_code=501, content=dict(
        _DISPATCH_PLANNING, aps_run_id=payload.get("aps_run_id")))


@app.get("/api/dispatch/runs")
def dispatch_runs():
    return []


@app.get("/api/dispatch/{run_id}/tasks")
def dispatch_tasks(run_id: str):
    return []


@app.get("/api/dispatch/{run_id}/issues")
def dispatch_issues(run_id: str):
    return []


@app.get("/api/dispatch/employees")
def dispatch_employees(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return []


@app.post("/api/dispatch/employees")
def dispatch_save_employee(payload: dict = Body(...),
                           x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return JSONResponse(status_code=501, content=_DISPATCH_PLANNING)


@app.get("/api/dispatch/attendance")
def dispatch_attendance(date: str = Query(...),
                        x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return []


@app.delete("/api/dispatch/{run_id}")
def dispatch_delete(run_id: str,
                    x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    return JSONResponse(status_code=501, content=_DISPATCH_PLANNING)


# ---------------- 考勤库班次（出勤日历对接，只读本地快照） ----------------

@app.get("/api/attendance/shifts")
def attendance_shifts():
    """考勤班次列表（含时段与休息段），供出勤设置页选择导入。只读本地快照。"""
    with store.tx() as con:
        shifts = store.rows(con, "SELECT * FROM att_shift ORDER BY shift_no")
        slots = store.rows(con, "SELECT * FROM att_timeslot")
        breaks = store.rows(con, "SELECT * FROM att_break_time")
        ss = store.rows(con, "SELECT * FROM att_shift_slot")
        sb = store.rows(con, "SELECT * FROM att_slot_break")
    slot_map = {s["id"]: s for s in slots}
    break_map = {b["id"]: b for b in breaks}
    out = []
    for sh in shifts:
        ts_ids = [x["timeslot_id"] for x in ss if x["shift_id"] == sh["id"]]
        tss = [slot_map[t] for t in ts_ids if t in slot_map]
        brs = []
        for t in tss:
            for x in sb:
                if x["timeslot_id"] == t["id"] and x["breaktime_id"] in break_map:
                    b = break_map[x["breaktime_id"]]
                    if b not in brs:
                        brs.append(b)
        out.append({
            "id": sh["id"], "shift_no": sh["shift_no"], "shift_name": sh["shift_name"],
            "timeslots": tss, "breaks": brs,
        })
    return {"shifts": out, "synced_at": _att_meta("attendance_synced_at")}


@app.get("/api/attendance/shifts/{shift_no}/slots")
def attendance_shift_slots(shift_no: str):
    """把某考勤班次（工作时段 - 休息段）转换为出勤日历 slots。"""
    d = attendance_shifts()
    for sh in d["shifts"]:
        if str(sh["shift_no"]).upper() == str(shift_no).upper():
            result = []
            for t in sh["timeslots"]:
                result.extend(shiftcal.slots_from_shift(
                    t.get("to_work_time"), t.get("off_work_time"), sh["breaks"]))
            # 合并同向段
            merged = []
            for a, b in sorted(set(result)):
                if merged and a <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], b))
                else:
                    merged.append((a, b))
            return {"shift_no": sh["shift_no"], "shift_name": sh["shift_name"],
                    "slots": shiftcal.shift_slots_out(merged)}
    raise HTTPException(status_code=404, detail="班次不存在: " + shift_no)


def _att_meta(k):
    with store.tx() as con:
        r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else ""


@app.get("/api/attendance/people")
def attendance_people(dept: Optional[str] = Query(None), limit: int = Query(200, le=2000)):
    """人员清单（工号/姓名/部门），派单与出勤查看用；只读本地快照。"""
    sql = ("SELECT p.pin,p.name,d.name dept FROM att_person p "
           "LEFT JOIN att_dept d ON d.id=p.dept_id")
    args = []
    if dept:
        sql += " WHERE d.name LIKE ?"
        args.append("%" + dept + "%")
    sql += " ORDER BY p.pin LIMIT ?"
    args.append(limit)
    with store.tx() as con:
        return store.rows(con, sql, args)


@app.get("/api/admin/attendance-config")
def admin_attendance_get(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """考勤系统数据库连接配置（后台配置页维护，只读同步使用）。"""
    _check_admin(x_admin_token)
    return {"values": config.load_attendance_config(), "file": config.ATTENDANCE_FILE,
            "note": "考勤库只读账号；保存后点【测试连接】验证，【重新同步】才写入本地 plan.db；仅在本地保存，不写考勤库。"}


@app.post("/api/admin/attendance-config")
def admin_attendance_post(payload: dict = Body(...),
                          x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    _check_admin(x_admin_token)
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    try:
        config.save_attendance_config(values)
    except ValueError as ex:
        raise HTTPException(status_code=400, detail=str(ex))
    return {"ok": True, "values": config.load_attendance_config()}


@app.post("/api/admin/attendance-config/test")
def admin_attendance_test(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """测试考勤库连接：用当前保存的配置做一次只读 SELECT 1（不写考勤库、不写本地库）。"""
    _check_admin(x_admin_token)
    cfg = config.load_attendance_config()
    try:
        sys.path.insert(0, config.TOOLS_DIR)
        from export_attendance import ps_query
        rows = ps_query(cfg, "SELECT 1 AS ok")
        return {"ok": True, "result": rows[:1]}
    except Exception as ex:
        raise HTTPException(status_code=500, detail="连接失败: " + str(ex))


@app.post("/api/attendance/sync")
def attendance_sync(x_admin_token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """重新同步考勤库只读快照（需后台登录）。只写本地 plan.db，不动考勤库。"""
    _check_admin(x_admin_token)
    import subprocess
    script = os.path.join(config.BASE_DIR, "tools", "export_attendance.py")
    try:
        r = subprocess.run([sys.executable, script], capture_output=True, timeout=300)
        out = r.stdout.decode("utf-8", "replace")
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[:500])
        return {"ok": True, "output": out[-2000:]}
    except Exception as ex:
        raise HTTPException(status_code=500, detail="同步失败: " + str(ex))
