"""MRP + APS 核心引擎（纯计算，不碰 MES）。

MRP 口径对齐 webajax/mrp/GenerateMrp.ashx
APS 排程资源=工作单元（PMBF_WORK_CELL，工序经 MBF_OP_ERESOURCE 关联）；
负荷工时按工序节拍 CYCLE_TIME 折算（件/小时 = 3600/节拍秒），无节拍用兜底产能。
不读设备（HP_EQUIP_CINV / MBF_EQUIPMENT 仅保留快照，不参与排程）。
"""
import datetime as dt
import json
import uuid
from collections import defaultdict

from app import config, store, shiftcal, excal, packaging


def _f(v, default=0.0):
    try:
        return float(v) if v not in (None, "", "NULL") else default
    except (TypeError, ValueError):
        return default


def _parse_date(s):
    if isinstance(s, dt.datetime):
        return s.date()
    if isinstance(s, dt.date):
        return s
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(str(s)[:10], fmt).date()
        except ValueError:
            pass
    return dt.date(2026, 1, 1)


def _iso(d):
    return d.strftime("%Y-%m-%d")


class Planner:
    def __init__(self, con):
        self.con = con
        self.mat = {}
        self.bom = defaultdict(list)
        self.stock = {}
        self.stock_uwm = {}
        self.route = {}
        self.route_line = {}
        self.ops = defaultdict(list)
        self.equip = {}
        self.equip_by_op = {}
        self.cell_by_op = {}
        self.cells = {}
        self.centers = {}
        self.locations = {}
        self.calendar = set()
        self.line_report = {}
        # 出勤日历（总日历 + 车间 + 多时段），按任务区域/工作中心匹配；改配置即时生效（每次 run 重新加载）
        self.calendar_plan = config.load_calendar_plan()
        self.scheme = None  # 出勤方案（方案1~4），由 run_aps 指定；None=用 active_scheme
        self.cal_cache = {}
        # 异常日历（阶段 72）：模具维修 / 工位异常期间禁排；每次 run 重新加载
        self.exception_plan = config.load_exception_calendar()
        self.exc_recs = excal.records(self.exception_plan)
        self.molds_by_inv = defaultdict(set)     # 物料 GID -> 关联模具 GID
        self.routes_by_mat = defaultdict(list)   # 物料 GID -> [(route_gid, is_default), ...]
        self._load()

    def _pack_demand_codes(self, mid):
        """阶段91：返回进入包装计划的顶层成品编码集合（BZFS 映射 PACK、排除预示）。
        口径与 packaging.generate 完全一致，避免 MRP 与包装件判定分叉：
          flow_match_keys 匹配 goodsflow → bzfs → type_by_bzfs == 'PACK'。
        这样 MRP 只对「真正要包装」的成品子件扣内部物流转移提前期。"""
        params, _ = self._pk_params_safe()
        if not params.get("enabled", True):
            return set()
        keys = params.get("flow_match_keys") or ["cus_code", "sxd_name", "inv_code"]
        type_map = {str(k): str(v) for k, v in (params.get("type_by_bzfs") or {}).items()}
        exclude_forecast = bool(params.get("exclude_forecast", True))
        flow = {}
        for g in store.rows(self.con, "SELECT * FROM goodsflow"):
            k = tuple(str(g.get(x) or "") for x in keys)
            flow.setdefault(k, g)
        sql = "SELECT * FROM demand WHERE qty>0"
        args = []
        if mid:
            sql += " AND mid=?"
            args.append(mid)
        codes = set()
        for d in store.rows(self.con, sql, tuple(args)):
            if exclude_forecast and int(_f(d.get("so_type"), 1)) == 2:
                continue
            k = tuple(str(d.get(x) or "") for x in keys)
            g = flow.get(k)
            if not g:
                continue
            bzfs = int(_f(g.get("bzfs"), -1))
            if type_map.get(str(bzfs)) == "PACK":
                codes.add(str(d.get("inv_code") or ""))
        return codes

    @staticmethod
    def _pk_params_safe():
        """读 PK.params，不 import packaging（避免 engine↔packaging 循环依赖）。"""
        cfg = config.load_process_types()
        for r in cfg.get("rules") or []:
            if str(r.get("key") or "").upper() == "PK":
                return r.get("params") or {}, cfg
        return {}, cfg

    def _load(self):
        for r in store.rows(self.con, "SELECT * FROM material"):
            self.mat[r["code"]] = r
        for r in store.rows(self.con, "SELECT * FROM bom"):
            self.bom[r["parent"]].append(r)
        # 阶段81：MRP 扣库基准改为结存口径（stock_balance，最近扎帐期期末+之后出入库）。
        # stock_view（UWM_BD_STOCK_VIEW 视图）仅作对照展示，不再参与扣库。
        for r in store.rows(self.con, "SELECT mrl_gid,qty FROM stock_balance"):
            self.stock[r["mrl_gid"]] = _f(r["qty"])
        for r in store.rows(self.con, "SELECT mrl_code,qty FROM stock_uwm"):
            self.stock_uwm[r["mrl_code"]] = _f(r["qty"])
        # 优先取默认路线，其余作为兜底（避免多条路线相互覆盖）
        for r in store.rows(self.con, "SELECT * FROM route_product WHERE is_default=0"):
            self.route.setdefault(r["material_gid"], r["route_gid"])
        for r in store.rows(self.con, "SELECT * FROM route_product WHERE is_default=1"):
            self.route[r["material_gid"]] = r["route_gid"]
        # 阶段 72：保留每个物料的全部路线（默认在前），供工位异常时切非默认工艺
        for r in store.rows(self.con, "SELECT * FROM route_product"):
            mg = r["material_gid"]
            if mg and r["route_gid"]:
                self.routes_by_mat[mg].append((r["route_gid"], int(_f(r["is_default"]))))
        for v in self.routes_by_mat.values():
            v.sort(key=lambda x: -x[1])   # 默认路线优先
        # 物料 GID -> 关联模具 GID（模具维修异常期间该物料禁排）
        for r in store.rows(self.con, "SELECT inv_gid,mold_gid FROM mold"):
            if r["inv_gid"] and r["mold_gid"]:
                self.molds_by_inv[r["inv_gid"]].add(r["mold_gid"])
        for r in store.rows(self.con, "SELECT * FROM route_line"):
            self.route_line[r["gid"]] = r
        for r in store.rows(self.con, "SELECT * FROM route_op ORDER BY op_seq"):
            self.ops[r["route_gid"]].append(r)
        for r in store.rows(self.con, "SELECT * FROM equipment"):
            self.equip[r["gid"]] = r
        for r in store.rows(self.con, "SELECT * FROM equip_op"):
            self.equip_by_op[r["op_gid"]] = r
        for r in store.rows(self.con, "SELECT * FROM work_cell"):
            self.cells[r["gid"]] = r
        for r in store.rows(self.con, "SELECT * FROM work_center"):
            self.centers[r["gid"]] = r
        for r in store.rows(self.con, "SELECT * FROM location"):
            self.locations[r["gid"]] = r
        # 工艺视图：物料编码 + 工序编码 → 冲次/焊点/配员（同一键可能多行，取第一条非空）
        for r in store.rows(self.con, "SELECT * FROM line_report"):
            k = (r["mrl_code"] or "", r["op_code"] or "")
            if k not in self.line_report:
                self.line_report[k] = r
        # 工序 → 工作单元：一个工序可能有多条资源记录，优先取有效 WORK_CELL_GID；不去重覆盖
        for r in store.rows(self.con, "SELECT * FROM op_cell"):
            cg = r["work_cell_gid"]
            if cg and cg in self.cells and cg not in self.cell_by_op:
                self.cell_by_op[r["op_gid"]] = cg
        for r in store.rows(self.con, "SELECT cal_date,status FROM calendar WHERE status=0"):
            self.calendar.add(_parse_date(r["cal_date"]))
        self.cal_min = min(self.calendar) if self.calendar else None
        self.cal_max = max(self.calendar) if self.calendar else None

    def is_workday(self, day):
        # 日历覆盖范围内按 MES 日历；范围外按周一至周五兜底，避免死循环
        if self.cal_min and self.cal_min <= day <= self.cal_max:
            return day in self.calendar
        return day.weekday() < 5

    def next_workday(self, day):
        d = day
        for _ in range(60):
            if self.is_workday(d):
                return d
            d += dt.timedelta(days=1)
        return d

    def prev_workday(self, day):
        d = day
        for _ in range(60):
            if self.is_workday(d):
                return d
            d -= dt.timedelta(days=1)
        return d

    def _available(self, code):
        m = self.mat.get(code)
        if not m:
            return 0.0
        return max(self.stock.get(m["gid"], 0.0) - _f(m["safe_qty"]), 0.0)

    def _lead_days(self, code):
        """顶层物料提前期（UDA1）。正式版 Get_TQQ 只读 MBB_BD_MRL，读不到就是 0，不回退工艺路线。
        路线 LEAD_TIME 在 MES 里有 277 天的异常值，回退会把交期倒排到半年前，故禁用。
        """
        m = self.mat.get(code)
        return _f(m["lead_days"]) if m else 0.0

    def _sub_lead_days(self, code):
        """子件生产提前期（天）：读物料表 UDA1N（秒）÷ 86400。
        用户 2026-11-27 定口径：UDA1 是采购提前期（天，作用外购件），
        逐层倒推必须用 UDA1N（秒，如 86400=1天、172800=2天）；空值当 0。
        不再用 UDA3（它是 I 8-10 / A 8-10 之类备注文本，抠数字会拼成 810 再被封顶 60 天）。"""
        m = self.mat.get(code)
        if not m:
            return 0.0
        v = _f(m["sub_lead_seconds"]) if "sub_lead_seconds" in m.keys() else 0.0
        return max(0.0, v / 86400.0)

    def _unit_cycle_seconds(self, code):
        """阶段94：顶层成品默认工艺路线的单件工时（秒/件）= 各工序 CYCLE_TIME 之和。
        CYCLE_TIME 单位秒/件（APS 口径 sph=3600/ct 印证），与 APS 负荷同源。
        无物料/无默认路线/全无节拍 → 返回 0，调用方回退固定提前期(UDA1)。"""
        m = self.mat.get(code)
        if not m:
            return 0.0
        rg = self.route.get(m["gid"])
        if not rg:
            return 0.0
        return round(sum(_f(op["cycle_time"]) for op in self.ops.get(rg, [])), 4)

    def _is_purchase(self, code):
        """外购件：01 开头（无工艺路线）、04 开头（低耗品）。前缀可在配置里改。
        注意：外购件判定只影响类型标记与 APS 排程；BOM 展开由 config.EXPAND_PURCHASE 控制。"""
        return any(str(code or "").startswith(p) for p in config.PURCHASE_PREFIXES)

    # ---------------- MRP ----------------
    def run_mrp(self, limit=300, so_types=None, mid=None, date_from=None, date_to=None,
                expand_purchase=None):
        """MRP 口径对齐正式版 .26 GenerateMrp.ashx：
        按 MID 批次隔离 → 按取货日 DGETDATE 范围过滤 → 取货日排序 → 逐条需求逐条 BOM 展开
        → 子件交期 = 父件交期 - 子件 UDA3（逐层减）→ 按日期先后扣减库存（累计占用）→ 倒排。
        三条口径（2026-11-24 对齐正式版）：
          1) 逐行不合并：每条需求/每条子件单独一条明细（正式版 listMrp.Add 无合并）
          2) 逐层减提前期：dd.dArriveDate = 父.dArriveDate - Get_TQQ(子件,UDA3)
          3) 外购件同样展开 BOM：正式版展开循环不判外购，01/04 若有 BOM 也向下展开
        """
        rid = "MRP" + dt.datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4].upper()
        now = dt.datetime.now().isoformat(timespec="seconds")

        # 批次隔离：正式版严格按 MID 取一个提取批次，避免历史批次重复计算。
        # 批次号 CCODE 形如 MRPyyyyMMddHHmmss，按它倒序才是真正的「最新提取批次」；
        # 不能按取货日期 DGETDATE 排（历史批次的取货日可能更晚）。
        batch_sql = ("SELECT mid,MAX(batch) batch_no,MAX(extract_date) ex FROM demand "
                     "WHERE mid IS NOT NULL AND mid<>'' GROUP BY mid ORDER BY batch_no DESC")
        batches = store.rows(self.con, batch_sql)
        if not mid and batches:
            mid = batches[0]["mid"]
        if expand_purchase is None:
            expand_purchase = config.EXPAND_PURCHASE
        brow = self.con.execute("SELECT date_field FROM demand_batch WHERE mid=?", (mid,)).fetchone()
        date_field = str((brow[0] if brow else "pickup") or "pickup").lower()
        ahead_days = config.finish_ahead_days()
        date_basis = ("取货日期(DGETDATE)-固定%d天" % ahead_days if date_field != "arrival"
                      else "交货日期(DARRIVEDATE)-运输入库提前期(TQQ_A+TQQ_B)")
        # 阶段94：MRP 回归纯 BOM 层级倒推。包装计划是另一套逻辑，阶段91–93 加在子件交期上的
        # 「内部物流转移 + 包装工时天数」全部撤销；包装工时/物流转移只在包装计划内生效。
        # 顶层成品计划开工改为「未发数量 × 单件工时（默认工艺路线各工序节拍秒/件之和）」倒推。
        top_worktime = config.mrp_top_worktime()
        workday_hours = config.top_workday_hours()
        worktime_max_days = config.top_worktime_max_days()
        params = {
            "limit": limit, "so_types": so_types, "max_level": config.MAX_BOM_LEVEL,
            "mid": mid, "date_basis": date_basis,
            "date_field": date_field, "finish_ahead_days": ahead_days,
            # 阶段94：顶层工时倒推参数（冻结供 audit 同口径复算）
            "mrp_top_worktime": bool(top_worktime),
            "top_workday_hours": workday_hours,
            "top_worktime_max_days": worktime_max_days,
            "purchase_prefix": list(config.PURCHASE_PREFIXES),
            "date_from": date_from, "date_to": date_to,
            "expand_purchase": bool(expand_purchase), "sub_lead_field": config.SUB_LEAD_FIELD,
            "sub_lead_max": config.SUB_LEAD_MAX, "row_mode": "no_merge",  # 逐行不合并
        }

        # 阶段101：净需求口径改为 IQUANTITY − COMPLETE_QTY（即 demand.qty）。
        # FHNUM 只是物流出库记录，不参与 MRP；只过滤 qty>0，不再减 shipped。
        sql = "SELECT * FROM demand WHERE qty>0"
        args = []
        if date_from:
            sql += " AND extract_date>=?"
            args.append(date_from)
        if date_to:
            sql += " AND extract_date<=?"
            args.append(date_to)
        if mid:
            sql += " AND mid=?"
            args.append(mid)
        if so_types:
            sql += " AND so_type IN (" + ",".join("?" for _ in so_types) + ")"
            args.extend(so_types)
        # 按「发交/取货日期先后」排序，正式版 order by darrivedate（此处即 DGETDATE）
        sql += " ORDER BY extract_date, inv_code, row_no"
        rows = store.rows(self.con, sql, tuple(args))
        # limit<=0 表示全算（页面已去掉「需求行数」控件）
        demands = rows[:limit] if limit and limit > 0 else rows

        # ============ 标准 MRP 低层码算法（用户 2026-11-25 指出的扣库顺序 bug）============
        # 问题：旧算法「先算完 L0 全部、再算 L1」。当同一物料既是顶层自身出货(L0)、
        # 又是别的成品的分件(L1)时（如 24239 6UB1A = 0300800112，L0 出货在 12-07、
        # L1 分件在 11-25），L0 的晚期行会先占掉库存，导致早期 L1 行 avail=0。
        #
        # 改法：按物料的【低层码 LLC】从小到大处理。处理某物料时，它的全部需求
        # （顶层出货 + 各父件展开来的分件）已收集齐，按【交期先后】排序后一次性
        # 扣库——早交期先分到库存。子件毛需求仍=父行净需求×用量（父物料已先算完）。
        # 逐行不合并、逐层减提前期、外购展开开关三条口径不变。
        top_rows = []
        for d in demands:
            # 用户 11:43 口径：按批次「日期口径」决定 MRP 交期基准。
            # pickup（默认）= 取货日期(DGETDATE) − 固定天数(finish_ahead_days，默认2)；
            # arrival = 交货日期(DARRIVEDATE) − 运输入库提前期(TQQ_A+TQQ_B)。
            # UDA1 物料采购提前期只在 plan_start 再倒推，避免重复扣减。
            # 阶段93：内部用 datetime 流转（date 减 timedelta(hours=12) 会丢小时），
            # due_date 存日期部分、due_ts 存完整时刻（0.5 天 = 12 小时真实体现）。
            if date_field == "arrival":
                base = d["due_date"] or d["extract_date"]
                offset = _f(d["trans_days"])
            else:
                base = d["extract_date"] or d["due_date"]
                offset = ahead_days
            due_dt = dt.datetime.combine(_parse_date(base), dt.time(0, 0)) - dt.timedelta(days=float(offset))
            due = due_dt.date().isoformat()
            # 阶段101：净需求 = 订单未完数量 = IQUANTITY − COMPLETE_QTY = qty。
            # shipped(FHNUM) 仅展示/对账，不参与计算；避免连续减导致负数。
            net_req = _f(d["qty"])
            if net_req <= 0:
                continue
            top_rows.append({
                "code": d["inv_code"], "due": due, "due_dt": due_dt,
                "so_type": int(_f(d["so_type"], 1)),
                "qty": net_req, "so_code": d["so_code"], "parent": "-1",
                "importer": str(d.get("importer") or ""),
                # 阶段102：订单取货日 DGETDATE（demand.extract_date），逐层原样继承。
                # 只用于明细展示/导出识别同一批订单；due/due_dt 仍是最迟完工日，计算不动。
                "order_due": str(d.get("extract_date") or ""),
                "trans_days": 0.0,  # 运输入库提前期已并入 due
                "level": 0,
            })

        # 低层码 = 物料在 BOM 任一路径中的最大深度；顶层需求物料至少为 0。
        # 迭代到收敛（上限 MAX_BOM_LEVEL，防 BOM 环），保证父物料的 LLC 一定小于子件。
        llc = {x["code"]: 0 for x in top_rows}
        for _ in range(config.MAX_BOM_LEVEL):
            changed = False
            for parent, kids in self.bom.items():
                if parent not in llc:
                    continue
                for b in kids:
                    child = b["child"]
                    want = min(llc[parent] + 1, config.MAX_BOM_LEVEL)
                    if llc.get(child, -1) < want:
                        llc[child] = want
                        changed = True
            if not changed:
                break

        # 待处理需求池：处理物料 code 时，它的全部需求应已由各父物料展开完毕
        pending = defaultdict(list)
        for x in top_rows:
            pending[x["code"]].append(x)

        allocated = defaultdict(float)
        details = []
        issues = []
        for code in sorted(llc, key=lambda c: (llc[c], c)):
            rows = pending.pop(code, [])
            if not rows:
                continue
            # 同一物料所有需求（自身出货 + 各层分件）按完整交期时刻从早到晚扣库，早交期优先
            rows.sort(key=lambda x: (x.get("due_dt") or dt.datetime.min, int(x["level"]),
                                     str(x["so_code"] or ""), -float(x["qty"])))
            m = self.mat.get(code)
            purchase = self._is_purchase(code)
            base_avail = self._available(code)
            for x in rows:
                due, q = x["due"], x["qty"]
                due_dt = x.get("due_dt") or dt.datetime.combine(_parse_date(due), dt.time(0, 0))
                avail = max(base_avail - allocated[code], 0.0)
                net = max(q - avail, 0.0)
                allocated[code] += min(q, avail)
                lead = x["trans_days"] + self._lead_days(code)
                # 阶段94：顶层成品计划开工 = 交期 − 未发数量×单件工时折算天数。
                # 单件工时 = 默认工艺路线各工序 CYCLE_TIME(秒/件)之和；
                # 折算天数 = q × 单件秒 ÷ 3600 ÷ 每班小时，受上限截断、回退到工作日。
                # 子件与无节拍件仍走旧的固定提前期(UDA1)，保持 BOM 层级倒推。
                top_days = 0.0
                if top_worktime and int(x["level"]) == 0 and not purchase:
                    unit_s = self._unit_cycle_seconds(code)
                    if unit_s > 0:
                        raw = q * unit_s / 3600.0 / float(workday_hours)
                        top_days = max(0.0, min(float(worktime_max_days), raw))
                if top_days > 0:
                    plan_start = _iso(self.prev_workday((due_dt - dt.timedelta(days=top_days)).date()))
                    lead = round(top_days, 4)  # 展示与实际倒推天数一致
                else:
                    plan_start = _iso(self.prev_workday((due_dt - dt.timedelta(days=float(lead))).date()))
                if purchase:
                    item_type = "外购"
                elif m and self.route.get(m["gid"]):
                    item_type = "自制"
                else:
                    item_type = "采购"
                details.append({
                    "run_id": rid, "so_code": x["so_code"], "parent_code": x["parent"],
                    "inv_code": code, "level": x["level"], "gross_qty": round(q, 4),
                    "stock_qty": round(avail, 4), "net_qty": round(net, 4), "due_date": due,
                    "due_ts": due_dt.strftime("%Y-%m-%d %H:%M"),
                    "order_due_date": x.get("order_due", ""),
                    "plan_start": plan_start, "lead_days": round(lead, 4),
                    "route_gid": None if purchase else (self.route.get(m["gid"]) if m else None),
                    "source_type": x["so_type"], "item_type": item_type, "importer": x.get("importer", ""),
                })
                if not m:
                    issues.append((rid, "NO_MATERIAL", code, "物料主数据缺失"))
                if purchase and not expand_purchase:
                    issues.append((rid, "PURCHASE_SKIP", code, f"{code[:2]} 开头外购件，开关关闭未展开 BOM"))
                elif x["level"] > 0 and not m:
                    issues.append((rid, "NO_BOM", code, "BOM 子件无主数据"))
                # 用本行净需求展开子件（父物料已算完，净需求确定）
                if net > 0 and x["level"] < config.MAX_BOM_LEVEL and (expand_purchase or not purchase):
                    # 阶段94（用户 2026-11-27 明确）：包装计划与 MRP 是两套独立逻辑。
                    # MRP 回归纯 BOM 层级倒推：子件交期 = 父件交期 − 物料表维护参数(UDA3)，逐层。
                    # 阶段91–93 加在 L0→L1 的「内部物流转移 + 包装工时天数」已全部撤销；
                    # 那些量只在包装计划内部用于排产，不再进入 MRP。
                    for b in self.bom.get(code, []):
                        child = b["child"]
                        child_due_dt = due_dt - dt.timedelta(days=self._sub_lead_days(child))
                        child_due = child_due_dt.date().isoformat()
                        pending[child].append({
                            "code": child, "due": child_due, "due_dt": child_due_dt,
                            "so_type": x["so_type"],
                            "qty": net * _f(b["qty"], 1.0),
                            "so_code": x["so_code"], "parent": code,
                            "importer": x.get("importer", ""),
                            "order_due": x.get("order_due", ""),  # 订单取货日逐层继承
                            "trans_days": 0.0, "level": x["level"] + 1,
                        })
        # 明细按完整交期时刻排序输出，便于直接核对「同物料各时刻的扣库先后」
        details.sort(key=lambda d: (str(d["due_ts"] or ""), int(d["level"]),
                                    str(d["inv_code"] or ""), str(d["so_code"] or "")))

        self.con.execute(
            "INSERT INTO mrp_run(run_id,created_at,params,status,demand_count,detail_count) VALUES (?,?,?,?,?,?)",
            (rid, now, json.dumps(params, ensure_ascii=False), "DONE", len(demands), len(details)),
        )
        self.con.executemany(
            """INSERT INTO mrp_detail(run_id,so_code,parent_code,inv_code,level,gross_qty,stock_qty,
               net_qty,due_date,due_ts,order_due_date,plan_start,lead_days,route_gid,source_type,item_type,importer)
               VALUES (:run_id,:so_code,:parent_code,:inv_code,:level,:gross_qty,:stock_qty,
               :net_qty,:due_date,:due_ts,:order_due_date,:plan_start,:lead_days,:route_gid,:source_type,:item_type,:importer)""",
            details,
        )
        self.con.executemany("INSERT INTO issue(run_id,kind,code,message) VALUES (?,?,?,?)", issues)
        return rid, len(demands), len(details), len(issues), mid

    # ---------------- APS · 异常日历辅助（阶段 72） ----------------
    def _mold_block(self, mat_gid, start, days=180):
        """物料关联的模具在排程窗口内是否有异常；返回 (hit_date, record, mold_ids)。"""
        mids = self.molds_by_inv.get(mat_gid) or set()
        if not mids or not self.exc_recs:
            return None, None, mids
        d, hit = excal.first_blocked(self.exc_recs, "MOLD", mids, start, days=days)
        return d, hit, mids

    def _wc_names_of_ops(self, ops):
        """工序列表用到的所有工位名（PMBF_WORK_CELL.NAME，供工位异常判定）。

        阶段 73：工位异常的对象必须是工位（work_cell），不是工作中心。
        工序未关联工作单元时回退工作中心名（与 aps_task.work_cell 的写入口径一致），
        保证旧配置里以工作中心名为 target 的记录仍可命中；新配置下拉只给工位。
        """
        names = set()
        for op in ops:
            cell_gid = self.cell_by_op.get(op["gid"])
            cell = self.cells.get(cell_gid) if cell_gid else None
            if cell and str(cell.get("name") or "").strip():
                names.add(str(cell["name"]))
                continue
            line = self.route_line.get(op["route_gid"])
            center = self.centers.get(line["wc_gid"]) if line else None
            if center:
                names.add(str(center["name"]))
        return names

    def _route_block(self, ops, start, days=180):
        """路线工序涉及的工位是否有异常；返回 (hit_date, record, cell_names)。"""
        names = self._wc_names_of_ops(ops)
        if not names or not self.exc_recs:
            return None, None, names
        d, hit = excal.first_blocked(self.exc_recs, "WC", names, start, days=days)
        return d, hit, names

    def _pick_route(self, mat_gid, base_route, start, code, rid, issues):
        """工位异常时切到非默认工艺的不同工作中心路线。

        返回 (route_gid, switched, note)：
        - 默认路线无工位异常 → 原路线；
        - 默认路线有工位异常 → 选第一条工作中心不异常的非默认路线；
        - 无可用备选 → 仍用原路线（模具/工位异常日期由 blocked 回调顺延）。
        """
        base_ops = self.ops.get(base_route, [])
        d0, hit0, wcs0 = self._route_block(base_ops, start)
        if not hit0:
            return base_route, False, ""
        alts = [rg for rg, _def in self.routes_by_mat.get(mat_gid, [])
                if rg and rg != base_route and self.ops.get(rg)]
        tried = []
        for rg in alts:
            # 与默认路线工作中心不同才有意义（同一工位异常切过去没用）
            alt_wcs = self._wc_names_of_ops(self.ops[rg])
            if not (alt_wcs - wcs0):
                tried.append(rg + "(同工位)")
                continue
            _d, hit, _names = self._route_block(self.ops[rg], start)
            if hit:
                tried.append(rg + "(亦异常)")
                continue
            issues.append((rid, "EXC_ROUTE_SWITCH", code,
                           f"工位「{'、'.join(sorted(wcs0))}」异常（{hit0['from']}~{hit0['to']}），"
                           f"自动切换到备选工艺路线 {rg}"))
            return rg, True, f"工位异常切备选工艺：{'、'.join(sorted(wcs0))} → {rg}"
        issues.append((rid, "EXC_NO_ALT_ROUTE", code,
                       f"工位「{'、'.join(sorted(wcs0))}」异常（{hit0['from']}~{hit0['to']}），"
                       f"无可用非默认工艺路线（已试 {len(tried)} 条），顺延到异常结束"))
        return base_route, False, f"工位异常无备选，顺延：{'、'.join(sorted(wcs0))}"

    def _blocked_of(self, mat_gid, mold_ids, wc_names):
        """构造 blocked(day) 回调：模具异常 + 工位异常（work_cell 名称）命中的日期禁排。"""
        if not self.exc_recs:
            return None
        def _b(day):
            for r in self.exc_recs:
                if not (r["da"] <= day <= r["db"]):
                    continue
                if r["type"] == "MOLD" and r["target"] in (mold_ids or ()):
                    return True
                if r["type"] == "WC" and r["target"] in (wc_names or ()):
                    return True
            return False
        return _b

    # ---------------- APS ----------------
    def _calendar_for(self, area_name, work_center_name, day=None):
        """按区域/工作中心命中车间，取该工作中心的出勤日历（三级继承 + 按月版本）。

        缓存 key 含月份：同一工作中心在不同月份可能用不同配置。
        未配时段时返回 None 走旧逻辑。
        """
        a, w = str(area_name or ""), str(work_center_name or "")
        month = shiftcal.month_key(day) if day is not None else "_"
        daykey = str(day)[:10] if day is not None else "_"
        mplan = (shiftcal.plan_for_date(self.calendar_plan, day, self.scheme)
                 if day is not None else shiftcal.plan_for_scheme(self.calendar_plan, self.scheme))
        shop = shiftcal.match_shop(mplan, a, w)
        team = shiftcal.team_for_wc(mplan, shop, w) if w else None
        # 阶段 71：缓存键必须到「日」，否则同月内单/双班切换会串用前一天的时段
        key = (a, w, month, daykey, str(team.get("name") or "") if team else "")
        if key in self.cal_cache:
            return self.cal_cache[key]
        cal = shiftcal.wc_calendar(mplan, w, shop, team) if w else shiftcal.shop_calendar(mplan, shop)
        # 没有可用时段配置 → 视为未启用新日历，回退旧的连续班次逻辑（兼容老配置）
        result = cal if (cal.get("slots") and shiftcal.day_capacity_hours(cal) > 0) else None
        self.cal_cache[key] = result
        return result

    def _outsource_window(self, plan_day, area_name, work_center_name, blocked=None):
        """委外计划：按 MRP 计划开工日 + 对应工作中心出勤日历落首个有效时段。

        阶段 88：MRP 已经算过委外计划，APS 不再用兜底节拍算负荷/排队占资源；
        这里只把开工日落到该工作中心出勤日历的第一个有效时段，完工取该时段结束。
        没有日历配置时回退到旧口径（下一工作日 08:00 起一段班次），保证历史配置可用。
        """
        cal = self._calendar_for(area_name, work_center_name, plan_day)
        if cal and cal.get("slots"):
            d = plan_day
            for _ in range(3660):
                if not (blocked and blocked(d)):
                    for ws, we in shiftcal.available_windows(d, cal):
                        if we > dt.datetime.combine(d, dt.time(0, 0)):
                            return ws, we
                d += dt.timedelta(days=1)
        d = self.next_workday(plan_day)
        for _ in range(3660):
            if not (blocked and blocked(d)):
                break
            d = d + dt.timedelta(days=1)
        s = dt.datetime.combine(d, dt.time(8, 0))
        return s, s + dt.timedelta(hours=config.SHIFT_HOURS * config.SHIFTS_PER_DAY * config.EFFICIENCY)

    def _allocate(self, resource, earliest, hours, busy, cal=None, blocked=None):
        """在资源日历上分配 hours 小时，返回 (start, end)。

        cal 为出勤日历（含多时段）时用 shiftcal 把工时切进出勤时段，
        自动跳过午休/非出勤日；cal=None 时回退旧逻辑（08:00 起连续班次）。
        blocked: 异常日历禁排日回调 blocked(day)->bool（阶段 72）。
        """
        if cal is not None:
            return shiftcal.allocate(resource, earliest, hours, busy, cal, blocked=blocked)
        return self._allocate_legacy(resource, earliest, hours, busy, blocked=blocked)

    def _allocate_legacy(self, resource, earliest, hours, busy, blocked=None):
        """兼容旧逻辑：固定 08:00 开工、连续班次（无午休）。"""
        day = earliest.date()
        t = dt.datetime.combine(day, dt.time(8, 0))
        if t < earliest:
            t = earliest
        remain = hours
        first_start = None
        guard = 0
        while remain > 0.00001:
            guard += 1
            if guard > 2000:
                raise RuntimeError(f"资源 {resource} 排程超过 2000 天，请检查负荷与日历")
            if not self.is_workday(t.date()) or (blocked and blocked(t.date())):
                t = dt.datetime.combine(t.date() + dt.timedelta(days=1), dt.time(8, 0))
                continue
            shift_start = dt.datetime.combine(t.date(), dt.time(8, 0))
            shift_end = shift_start + dt.timedelta(hours=config.SHIFT_HOURS * config.SHIFTS_PER_DAY * config.EFFICIENCY)
            if t >= shift_end:
                t = dt.datetime.combine(t.date() + dt.timedelta(days=1), dt.time(8, 0))
                continue
            # 找出该资源当日已占用区间之后的空档
            intervals = sorted(busy.get(resource, []))
            for s, e in intervals:
                if e <= t:
                    continue
                if s >= shift_end:
                    break
                if t < e and s < shift_end:
                    t = e
            if t >= shift_end:
                t = dt.datetime.combine(t.date() + dt.timedelta(days=1), dt.time(8, 0))
                continue
            use = min(remain, (shift_end - t).total_seconds() / 3600.0)
            start = t
            if first_start is None:
                first_start = start
            end = t + dt.timedelta(hours=use)
            busy.setdefault(resource, []).append((start, end))
            remain -= use
            t = end
            if remain > 0.00001:
                t = dt.datetime.combine(t.date() + dt.timedelta(days=1), dt.time(8, 0))
        return first_start, end

    def run_aps(self, mrp_run_id, limit=None, scheme=None):
        rid = "APS" + dt.datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4].upper()
        self.scheme = str(scheme) if scheme else None
        self.cal_cache = {}
        params = {
            "scheme": self.scheme or str(self.calendar_plan.get("active_scheme") or "方案1"),
            "shift_hours": config.SHIFT_HOURS, "shifts": config.SHIFTS_PER_DAY,
            "efficiency": config.EFFICIENCY, "ct_unit": config.CYCLE_TIME_UNIT,
            "default_sph": config.DEFAULT_SPH, "due_weight": config.DUE_WEIGHT,
            "resource_basis": "WORK_CELL", "sph_basis": "CYCLE_TIME", "use_equipment": False,
        }
        # 出勤日历摘要（总日历时段 + 车间数），供前端/校验展示本批排程用的日历口径。
        # 月度版本化结构下顶层没有 global/shops，必须取 active_month 的单月配置作为代表口径，
        # 否则摘要会误显示为空（实际排程仍按每个任务日期逐月取配置，见 _calendar_for）。
        _cal_one = shiftcal.plan_for_scheme(self.calendar_plan, self.scheme)
        _gcal = shiftcal.global_calendar(_cal_one)
        params["calendar"] = {
            "enabled": bool(_gcal.get("slots")),
            "global_slots": shiftcal.norm_slots_out(_gcal.get("slots")),
            "scheme": params["scheme"],
            "schemes": shiftcal.available_schemes(self.calendar_plan),
            "shops": [{"name": s.get("name"), "inherit": bool(s.get("inherit", True)),
                       "areas": s.get("areas") or [], "work_centers": s.get("work_centers") or []}
                      for s in shiftcal.shop_list(_cal_one)],
        }
        # 工艺区分：规则/限制参数全部来自 config/process_types.json，本阶段只打标不施加限制。
        # 后续各工艺的限制在这里按 p["params"] 读取，改参数无需改源码。
        pcfg = config.load_process_types()
        pcounts = defaultdict(int)
        now = dt.datetime.now().isoformat(timespec="seconds")

        sql = """SELECT * FROM mrp_detail WHERE run_id=? AND net_qty>0 AND route_gid IS NOT NULL
                 ORDER BY due_date, source_type DESC, level DESC"""
        details = store.rows(self.con, sql, (mrp_run_id,))
        if limit:
            details = details[:limit]

        # 优先级：交期 + 订单类型（正式优先）
        details.sort(key=lambda d: (d["due_date"], -_f(d["source_type"], 1)))

        busy = {}
        tasks, issues = [], []
        for d in details:
            code = d["inv_code"]
            m = self.mat.get(code)
            if not m:
                continue
            qty = d["net_qty"]
            due = _parse_date(d["due_date"])
            # 阶段 72：工位异常 → 优先切非默认工艺的不同工作中心路线
            route_gid, switched, switch_note = self._pick_route(
                d.get("material_gid") or (m.get("gid") if m else ""),
                d["route_gid"], due, code, rid, issues)
            ops = self.ops.get(route_gid, [])
            if not ops:
                if route_gid != d["route_gid"]:
                    issues.append((rid, "NO_ROUTE", code, "备选工艺路线无工序，回退默认路线"))
                    route_gid = d["route_gid"]
                    ops = self.ops.get(route_gid, [])
                if not ops:
                    issues.append((rid, "NO_ROUTE", code, "工艺路线无工序"))
                    continue
            mat_gid = m.get("gid") or ""
            _md, mold_hit, mold_ids = self._mold_block(mat_gid, due)
            if mold_hit:
                issues.append((rid, "EXC_MOLD", code,
                               f"模具 {mold_hit['target']} 维修异常（{mold_hit['from']}~{mold_hit['to']}），"
                               f"该期间禁止安排生产，自动顺延"))
            earliest = dt.datetime.combine(self.next_workday(due), dt.time(8, 0))
            # 倒排：从交期往前推全部工序工时（粗估）
            total_h = 0.0
            # 出勤日历：该任务所需工序所在车间/区域匹配的日历（含多时段/午休），
            # 按 task 用到的所有工位取「首个命中」；一个简单的零件通常落在同一车间。
            task_cal = None
            op_data = []
            for op in ops:
                cell_gid = self.cell_by_op.get(op["gid"])
                cell = self.cells.get(cell_gid) if cell_gid else None
                center = None
                if cell:
                    cell_name, res_key, cell_src = cell["name"], cell_gid, "工作单元"
                    center = self.centers.get(cell["work_center_gid"])
                else:
                    # 工序未维护工作单元时，回退到路线所属工作中心（100% 覆盖），
                    # 避免用工序名冒充工位名；两者都没有才用工序名占位。
                    line = self.route_line.get(op["route_gid"])
                    center = self.centers.get(line["wc_gid"]) if line else None
                    if center:
                        cell_name, res_key, cell_src = center["name"], "中心-" + center["gid"], "工作中心"
                        issues.append((rid, "USE_WORK_CENTER", code,
                                       f"工序 {op['op_code']} 未关联工作单元，回退工作中心「{center['name']}」（需维护 MBF_OP_ERESOURCE）"))
                    else:
                        cell_name = op["op_name"] or op["op_code"] or "未分配工位"
                        res_key, cell_src = "工序-" + (op["gid"] or op["op_code"] or "UNKNOWN"), "工序占位"
                        issues.append((rid, "NO_WORK_CELL", code,
                                       f"工序 {op['op_code']} 既无工作单元也无工作中心，按工序占位（需维护主数据）"))
                # 区域 / 工作中心分类：工位→工作中心→区域，取不到则留空
                center_name = center["name"] if center else ""
                area_name = ""
                if center:
                    loc = self.locations.get(center["location_gid"])
                    area_name = loc["name"] if loc else ""
                # 外委判定以「区域（所属场所）」为准：区域名含「委外/外委」即委外。
                # 不能看工作中心名称——委外区域下有 36 个工作中心，仅 6 个打了 IS_OUTSOURCING，
                # 多数名称如「通万生产线」「老河口东风机械生产线」「襄阳志达」完全不含委外字样。
                # 反向核查：无任何名称含委外的工作中心落在非委外区域，故区域判定是权威且完备的。
                is_out = ("委外" in area_name or "外委" in area_name)
                if task_cal is None:
                    task_cal = self._calendar_for(area_name, center_name, due)
                p = config.classify_process(pcfg, area_name, center_name, op["op_name"])
                # 阶段 88：MRP 已经算过委外计划，APS 不再用兜底节拍做有限产能/负荷。
                # 委外任务只按 MRP 计划开工日 + 对应工作中心出勤日历落时间，不占内部资源。
                if is_out:
                    sph, hours = 0.0, 0.0
                else:
                    ct = _f(op["cycle_time"])
                    if ct > 0:
                        sph = 3600.0 / ct
                    else:
                        sph = config.DEFAULT_SPH
                        issues.append((rid, "NO_BEAT", code,
                                       f"工序 {op['op_code']} 无节拍(CYCLE_TIME=0)，用兜底 {sph:.0f}件/h（需维护主数据）"))
                    hours = qty / sph
                    total_h += hours
                op_data.append((op, cell_name, res_key, center_name, area_name, sph, hours, p, is_out))
            # 异常日历禁排：模具异常（物料级）+ 工位异常（工序 work_cell 级，阶段 73）
            # op_data[1] = cell_name（有工作单元取 PMBF_WORK_CELL.NAME，否则回退工作中心名）
            used_cells = set(str(x) for x in (od[1] for od in op_data) if str(x))
            blocked = self._blocked_of(mat_gid, mold_ids, used_cells)
            cur = earliest - dt.timedelta(hours=total_h + 24)
            for oi, (op, cell_name, res, center_name, area_name, sph, hours, p, is_out) in enumerate(op_data):
                # 异常切换说明只写第一道工序，避免同一任务每道工序重复显示
                exc_warn = switch_note if oi == 0 else ""
                busy.setdefault(res, [])
                if is_out:
                    # 委外：只看 MRP 计划开工日 + 该工作中心出勤日历，不走有限产能排队，也不写 busy
                    raw_start = d.get("plan_start") or d.get("due_date") or d["due_date"]
                    try:
                        plan_day = dt.date.fromisoformat(str(raw_start)[:10])
                    except ValueError:
                        plan_day = due
                    start, end = self._outsource_window(plan_day, area_name, center_name, blocked)
                    out_warn = "外委计划：不占内部产能，按工作中心出勤日历落开工"
                else:
                    avail_from = max(cur, self._last_end(res, busy))
                    start, end = self._allocate(res, avail_from, hours, busy, cal=task_cal, blocked=blocked)
                    out_warn = ""
                late = end.date() > due
                lr = self.line_report.get((code, op["op_code"])) or {}
                pcounts[p["label"]] += 1
                tasks.append({
                    "run_id": rid, "mrp_run_id": mrp_run_id, "so_code": d["so_code"],
                    "so_type": int(_f(d.get("source_type"), 1)),
                    # 工艺区分字段随任务写入内存（表结构不改）；接口按当前配置实时重算展示值
                    "process_type": p["key"], "process_label": p["label"], "process_color": p["color"],
                    "inv_code": code, "op_seq": int(_f(op["op_seq"])), "op_code": op["op_code"],
                    "op_name": op["op_name"], "equip_code": "", "equip_name": "",
                    "work_cell": cell_name, "inv_name": (m.get("name") or "") if m else "",
                    "area_name": area_name, "work_center_name": center_name,
                    "qty": round(qty, 4), "sph": round(sph, 4),
                    "beat": round(_f(op["cycle_time"]), 4), "people": _f(op["prepare_time"]),
                    "punch": _f(lr.get("ccxs")), "weldpoint": _f(lr.get("weldpoint")),
                    "manning": _f(lr.get("manning")),
                    "load_hours": round(hours, 4),
                    "plan_start": start.strftime("%Y-%m-%d %H:%M:%S"),
                    "plan_end": end.strftime("%Y-%m-%d %H:%M:%S"),
                    "due_date": _iso(due),
                    "status": "LATE" if late else "OK",
                    "warning": "；".join(x for x in ("超交期" if late else "", exc_warn, out_warn) if x),
                })
                cur = end

        params["process_rules"] = [{"key": r["key"], "label": r["label"]} for r in pcfg.get("rules") or []]
        params["process_counts"] = dict(pcounts)
        params["exception_calendar"] = excal.summary(self.exception_plan)
        self.con.execute(
            "INSERT INTO aps_run(run_id,created_at,mrp_run_id,params,status,task_count) VALUES (?,?,?,?,?,?)",
            (rid, now, mrp_run_id, json.dumps(params, ensure_ascii=False), "DONE", len(tasks)),
        )
        self.con.executemany(
            """INSERT INTO aps_task(run_id,mrp_run_id,so_code,inv_code,inv_name,so_type,op_seq,op_code,op_name,
               equip_code,equip_name,work_cell,area_name,work_center_name,qty,sph,beat,people,load_hours,
               punch,weldpoint,manning,plan_start,plan_end,due_date,status,warning)
               VALUES (:run_id,:mrp_run_id,:so_code,:inv_code,:inv_name,:so_type,:op_seq,
               :op_code,:op_name,:equip_code,:equip_name,:work_cell,:area_name,:work_center_name,:qty,:sph,:beat,:people,
               :load_hours,:punch,:weldpoint,:manning,:plan_start,:plan_end,:due_date,:status,:warning)""",
            tasks,
        )
        self.con.executemany("INSERT INTO issue(run_id,kind,code,message) VALUES (?,?,?,?)", issues)
        return rid, len(tasks), len(issues)

    @staticmethod
    def _last_end(resource, busy):
        iv = busy.get(resource) or []
        return max((e for _, e in iv), default=dt.datetime.min)
