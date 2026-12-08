"""自动排产独立服务 — 全局配置（环境变量给默认值，页面后台配置可覆盖并即时生效）"""
import hashlib
import hmac
import json
import os
import secrets
import time

from app import workcal

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "plan.db")
RAW_DIR = os.path.join(DATA_DIR, "raw")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# MES 只读数据源（生产切换只需改环境变量）
MES_HOST = os.getenv("MES_ORACLE_HOST", "192.168.0.28")
MES_PORT = os.getenv("MES_ORACLE_PORT", "1521")
MES_SERVICE = os.getenv("MES_ORACLE_SERVICE", "ORCL")
MES_USER = os.getenv("MES_ORACLE_USER", "")
MES_PASS = os.getenv("MES_ORACLE_PASS", "")

# 排程参数
MAX_BOM_LEVEL = int(os.getenv("APS_MAX_BOM_LEVEL", "10"))
SHIFT_HOURS = float(os.getenv("APS_SHIFT_HOURS", "8"))       # 每日每资源可用工时
SHIFTS_PER_DAY = int(os.getenv("APS_SHIFTS_PER_DAY", "1"))   # 班次
EFFICIENCY = float(os.getenv("APS_EFFICIENCY", "0.85"))      # 效率系数
DEFAULT_SPH = float(os.getenv("APS_DEFAULT_SPH", "100"))           # 无设备无工时兜底：件/小时
CYCLE_TIME_UNIT = os.getenv("APS_CT_UNIT", "SECOND")                # 工序 CYCLE_TIME 单位（旧版按秒处理）
FREEZE_DAYS = int(os.getenv("APS_FREEZE_DAYS", "0"))         # 冻结期（天）
DUE_WEIGHT = float(os.getenv("APS_DUE_WEIGHT", "0.7"))       # 交期权重
TYPE_WEIGHT = float(os.getenv("APS_TYPE_WEIGHT", "0.3"))     # 订单类型权重

# 外购件编码前缀（01=外购件无工艺路线，04=低耗品也是外购；判定仅用于标记类型/APS）
PURCHASE_PREFIXES = tuple(x.strip() for x in os.getenv("APS_PURCHASE_PREFIX", "01,04").split(",") if x.strip())
# 外购件是否展开 BOM：正式版 GenerateMrp.ashx 的 BOM 展开循环不判外购，01/04 同样向下展开。
# 默认 True 与正式版对齐；置 0 可回到旧行为（外购件不展开）。
EXPAND_PURCHASE = os.getenv("APS_EXPAND_PURCHASE", "1") not in ("0", "false", "False", "no")
# 逐层减提前期使用的子件字段（本地别名，来自 material 映射的 UDA3 抠数字）。
SUB_LEAD_FIELD = os.getenv("APS_SUB_LEAD_FIELD", "sub_lead_days")
SUB_LEAD_MAX = int(os.getenv("APS_SUB_LEAD_MAX", "60"))   # UDA3 抠数字异常值（如日期串）保护上限（天）

CONFIG_DIR = os.path.join(BASE_DIR, "config")
TOOLS_DIR = os.path.join(BASE_DIR, "tools")
CLASSES_DIR = os.path.join(TOOLS_DIR, "classes")
MAPPING_FILE = os.getenv("APS_MAPPING_FILE", os.path.join(CONFIG_DIR, "mapping.json"))
MAPPING_DEFAULT_FILE = os.path.join(CONFIG_DIR, "mapping.default.json")
# MRP 结果分类规则（区域→冲压/焊装/涂装/委外/采购），对齐正式系统 GetTYPE
PLAN_CATEGORIES_FILE = os.getenv("APS_PLAN_CATEGORIES_FILE", os.path.join(CONFIG_DIR, "plan_categories.json"))
PLAN_CATEGORIES_DEFAULT_FILE = os.path.join(CONFIG_DIR, "plan_categories.default.json")
# 工艺区分 + 各工艺排产限制参数（后台可改，改完立即生效；引擎按 key 读取 params）
PROCESS_TYPES_FILE = os.getenv("APS_PROCESS_TYPES_FILE", os.path.join(CONFIG_DIR, "process_types.json"))
PROCESS_TYPES_DEFAULT_FILE = os.path.join(CONFIG_DIR, "process_types.default.json")
# 出勤日历（总日历 + 车间 + 多时段），APS 排程按此把任务切进出勤时段
CALENDAR_PLAN_FILE = os.getenv("APS_CALENDAR_PLAN_FILE", os.path.join(CONFIG_DIR, "calendar_plan.json"))
CALENDAR_PLAN_DEFAULT_FILE = os.path.join(CONFIG_DIR, "calendar_plan.default.json")
# 异常日历（模具维修 / 工位异常期间禁排），独立于出勤日历；预留外部系统数据导入
EXCEPTION_CALENDAR_FILE = os.getenv("APS_EXCEPTION_CALENDAR_FILE", os.path.join(CONFIG_DIR, "exception_calendar.json"))
EXCEPTION_CALENDAR_DEFAULT_FILE = os.path.join(CONFIG_DIR, "exception_calendar.default.json")
# 考勤系统（SQL Server）数据库连接配置：后台配置页维护，tools/export_attendance.py 只读同步时使用
ATTENDANCE_FILE = os.getenv("APS_ATTENDANCE_FILE", os.path.join(CONFIG_DIR, "attendance.json"))
ATTENDANCE_KEYS = ("host", "db", "user", "password", "note")
ATTENDANCE_DEFAULTS = {
    "host": "127.0.0.1", "db": "security_db", "user": "<账号>", "password": "<密码>",
    "note": "考勤库只读账号；只同步到本地 plan.db，不写考勤库。",
}

# MES 取数工具链（可环境变量覆盖，便于换机器/换客户端）
MES_JDK = os.getenv("MES_JDK", r"F:/00 MES相关/AI使用/Mestar_Home-7415-final/jdk1.8.0_181/bin/java.exe")
MES_OJDBC = os.getenv("MES_OJDBC", r"F:/00 MES相关/AI使用/Mestar_Home-7415-final/config/lib/ojdbc6-11.2.0.3.jar")

API_HOST = os.getenv("APS_API_HOST", "0.0.0.0")
API_PORT = int(os.getenv("APS_API_PORT", "9100"))
# 出勤设置页免密开关（1=免密；0/false=恢复密码）。可由 config/server.json 覆盖。
CALENDAR_NO_AUTH = os.getenv("APS_CALENDAR_NO_AUTH", "1")


# ---------------- 后台配置（密码保护） ----------------
ADMIN_FILE = os.getenv("APS_ADMIN_FILE", os.path.join(CONFIG_DIR, "admin.json"))
SERVER_FILE = os.getenv("APS_SERVER_FILE", os.path.join(CONFIG_DIR, "server.json"))
ADMIN_TOKEN_SECONDS = 3600

# 页面【服务器配置】可改的项；API_HOST/API_PORT 需重启服务才生效
SERVER_KEYS = (
    "MES_HOST", "MES_PORT", "MES_SERVICE", "MES_USER", "MES_PASS",
    "MES_JDK", "MES_OJDBC", "API_HOST", "API_PORT", "CALENDAR_NO_AUTH",
)

# 每日自动 MES 快照同步（阶段100）：独立配置，不混进 server.json，避免误改连接参数。
# start/end 留空 = 沿用上一次同步的 demand_range；都没有才用内置兜底日期。
AUTO_SYNC_FILE = os.getenv("APS_AUTO_SYNC_FILE", os.path.join(CONFIG_DIR, "auto_sync.json"))
AUTO_SYNC_DEFAULTS = {
    "enabled": True,
    "time": "02:00",
    "start": "",
    "end": "",
    "clear_demand_batches": False,
    "catch_up": True,
}


def calendar_no_auth():
    """出勤设置免密开关（默认开）：1/true=出勤页及其接口无需密码，0/false=恢复登录。
    只影响出勤日历/异常日历相关接口，后台配置其它接口（服务器/映射/分类等）始终需要密码。"""
    return str(CALENDAR_NO_AUTH).strip().lower() not in ("0", "false", "no", "off")


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return dict(default)


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def admin_init():
    """首次启动生成 admin.json；之后以文件为准（改密码走后台接口）。"""
    d = _read_json(ADMIN_FILE, {})
    if d.get("salt") and d.get("hash"):
        return
    pw = os.getenv("APS_ADMIN_PASSWORD", "admin123")
    salt = secrets.token_hex(16)
    d = {"salt": salt, "hash": hashlib.sha256((salt + pw).encode("utf-8")).hexdigest(),
         "note": "首次启动默认密码 admin123，请尽快在后台修改"}
    _write_json(ADMIN_FILE, d)


def admin_verify(password):
    d = _read_json(ADMIN_FILE, {})
    if not d.get("salt") or not d.get("hash"):
        return False
    h = hashlib.sha256((d["salt"] + str(password or "")).encode("utf-8")).hexdigest()
    return hmac.compare_digest(h, d["hash"])


def admin_set_password(new_password):
    if not str(new_password or ""):
        raise ValueError("新密码不能为空")
    salt = secrets.token_hex(16)
    _write_json(ADMIN_FILE, {
        "salt": salt,
        "hash": hashlib.sha256((salt + str(new_password)).encode("utf-8")).hexdigest(),
    })


def load_server():
    """返回可编辑配置；文件里没有的键回落到当前内存值。"""
    d = _read_json(SERVER_FILE, {})
    return {k: str(globals()[k]) for k in SERVER_KEYS if k not in d} | {
        k: str(d[k]) for k in SERVER_KEYS if k in d
    }


def apply_server():
    """server.json 中出现的键覆盖环境变量，启动时调用一次。"""
    d = _read_json(SERVER_FILE, {})
    for k, v in d.items():
        if k not in SERVER_KEYS:
            continue
        cur = globals()[k]
        try:
            globals()[k] = type(cur)(v)
        except (TypeError, ValueError):
            pass


def save_server(values):
    d = _read_json(SERVER_FILE, {})
    for k in SERVER_KEYS:
        if k in values:
            d[k] = str(values[k])
    _write_json(SERVER_FILE, d)
    apply_server()


def _auto_sync_time(s):
    """校验 HH:MM，非法时回退默认 02:00。"""
    s = str(s or "").strip()
    try:
        hh, mm = [int(x) for x in s.split(":")[:2]]
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return "%02d:%02d" % (hh, mm)
    except (ValueError, IndexError):
        pass
    return str(AUTO_SYNC_DEFAULTS["time"])


def _auto_sync_day(s):
    s = str(s or "").strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-" and \
       s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit():
        return s
    return ""


def load_auto_sync():
    """读取每日自动同步配置；文件缺失/损坏时用内置默认（默认开启）。"""
    d = dict(AUTO_SYNC_DEFAULTS)
    d.update(_read_json(AUTO_SYNC_FILE, {}))
    out = {
        "enabled": str(d.get("enabled", True)).strip().lower() not in ("0", "false", "no", "off"),
        "time": _auto_sync_time(d.get("time")),
        "start": _auto_sync_day(d.get("start")),
        "end": _auto_sync_day(d.get("end")),
        "clear_demand_batches": str(d.get("clear_demand_batches", False)).strip().lower()
                                in ("1", "true", "yes", "on"),
        "catch_up": str(d.get("catch_up", True)).strip().lower() not in ("0", "false", "no", "off"),
    }
    if out["start"] and out["end"] and out["start"] > out["end"]:
        out["start"], out["end"] = "", ""
    return out


def save_auto_sync(values):
    """保存每日自动同步配置（后台接口调用）；时间/日期校验后原子写入。"""
    cur = load_auto_sync()
    src = values if isinstance(values, dict) else {}
    for k in ("enabled", "clear_demand_batches", "catch_up"):
        if k in src:
            cur[k] = bool(src[k])
    if "time" in src:
        cur["time"] = _auto_sync_time(src["time"])
    for k in ("start", "end"):
        if k in src:
            cur[k] = _auto_sync_day(src[k])
    if cur["start"] and cur["end"] and cur["start"] > cur["end"]:
        raise ValueError("自动同步起始日期不能晚于结束日期")
    out = dict(cur)
    out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(AUTO_SYNC_FILE, out)
    return cur


# MRP 结果分类默认规则（config/plan_categories.json 缺失时兜底）
_DEFAULT_PLAN_CATEGORIES = {
    "all_label": "拆分列表",
    "rules": [
        {"key": "CG", "label": "采购计划", "code_prefixes": ["01", "04"], "item_types": [], "area_keywords": []},
        {"key": "WW", "label": "委外计划", "item_types": [], "area_keywords": ["委外", "外委", "代加工"]},
        {"key": "CY", "label": "冲压计划", "item_types": [], "area_keywords": ["冲压"]},
        {"key": "HJ", "label": "焊装计划", "item_types": [], "area_keywords": ["焊接", "焊装"]},
        {"key": "TZ", "label": "涂装计划", "item_types": [], "area_keywords": ["涂装"]},
        {"key": "PK", "label": "包装装配", "item_types": [], "area_keywords": ["包装", "装配"]},
        {"key": "XL", "label": "下料", "work_center_keywords": ["下料"]},
        {"key": "ERR", "label": "异常零件", "no_route": True},
    ],
    "fallback_key": "ALL",
    "fallback_label": "未分类",
}


def load_plan_categories():
    """读取 MRP 结果分类规则；文件缺失/损坏时回落到内置默认。"""
    d = _read_json(PLAN_CATEGORIES_FILE, {})
    if not d.get("rules"):
        d = dict(_DEFAULT_PLAN_CATEGORIES)
    return d


def save_plan_categories(payload):
    """保存分类规则（后台配置页调用）。校验结构后原子写入，返回写入的文件路径。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("rules"), list):
        raise ValueError("规则格式错误：rules 必须是数组")
    keys = set()
    for i, r in enumerate(payload["rules"]):
        if not isinstance(r, dict):
            raise ValueError(f"第 {i+1} 条规则不是对象")
        k = str(r.get("key") or "").strip()
        if not k:
            raise ValueError(f"第 {i+1} 条规则缺少编码(key)")
        if k in keys or k == payload.get("fallback_key", "ALL"):
            raise ValueError(f"分类编码重复或占用保留字：{k}")
        keys.add(k)
        if not str(r.get("label") or "").strip():
            raise ValueError(f"第 {i+1} 条规则缺少名称(label)")
        for f in ("code_prefixes", "area_keywords", "work_center_keywords", "item_types"):
            if f in r and not isinstance(r[f], list):
                raise ValueError(f"第 {i+1} 条规则的 {f} 必须是数组")
    # 保留说明文字，写入更新时间
    out = dict(payload)
    out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(PLAN_CATEGORIES_FILE, out)
    return PLAN_CATEGORIES_FILE


def reset_plan_categories():
    """恢复出厂分类规则（从 default 模板复制，兼容模板缺失时用内置默认）。"""
    d = _read_json(PLAN_CATEGORIES_DEFAULT_FILE, {})
    if not d.get("rules"):
        d = dict(_DEFAULT_PLAN_CATEGORIES)
    _write_json(PLAN_CATEGORIES_FILE, d)
    return d


# ---------------- 工艺区分 + 排产限制参数（规则按顺序首命中） ----------------
_DEFAULT_PROCESS_TYPES = {
    "note": "规则按顺序匹配；params 为预留限制参数，后续限制只在引擎里按 key 读取",
    "rules": [
        {"key": "WW", "label": "外委", "area_keywords": ["委外", "外委", "代加工"],
         "work_center_keywords": [], "op_keywords": [], "color": "#7b4ab5", "params": {}},
        {"key": "TZ", "label": "涂装", "area_keywords": ["涂装"], "work_center_keywords": ["涂装"],
         "op_keywords": [], "color": "#1f77b4", "params": {}},
        {"key": "HJ", "label": "焊接", "area_keywords": ["焊接", "焊装"],
         "work_center_keywords": ["焊接", "焊装"], "op_keywords": [], "color": "#e07a1f", "params": {}},
        {"key": "CY", "label": "冲压", "area_keywords": ["冲压"], "work_center_keywords": ["下料", "剪切"],
         "op_keywords": [], "color": "#2a9d55", "params": {}},
        {"key": "PK", "label": "包装", "area_keywords": ["包装", "装配"],
         "work_center_keywords": [], "op_keywords": [], "color": "#c2185b", "params": {}},
    ],
    "fallback": {"key": "QT", "label": "其他", "color": "#777777", "params": {}},
}


def load_process_types():
    d = _read_json(PROCESS_TYPES_FILE, {})
    if not isinstance(d.get("rules"), list) or not d.get("fallback"):
        d = json.loads(json.dumps(_DEFAULT_PROCESS_TYPES))
    return d


def save_process_types(payload):
    """保存工艺规则与限制参数；校验结构后原子写入，页面保存后立即生效。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("rules"), list):
        raise ValueError("规则格式错误：rules 必须是数组")
    keys = set()
    for i, r in enumerate(payload["rules"]):
        if not isinstance(r, dict):
            raise ValueError(f"第 {i+1} 条规则不是对象")
        k = str(r.get("key") or "").strip()
        if not k or k in keys:
            raise ValueError(f"第 {i+1} 条规则缺少编码或编码重复")
        if not str(r.get("label") or "").strip():
            raise ValueError(f"第 {i+1} 条规则缺少名称")
        keys.add(k)
        for f in ("area_keywords", "work_center_keywords", "op_keywords"):
            if f in r and not isinstance(r[f], list):
                raise ValueError(f"第 {i+1} 条规则的 {f} 必须是数组")
        if "params" in r and not isinstance(r["params"], dict):
            raise ValueError(f"第 {i+1} 条规则的 params 必须是 JSON 对象")
    fb = payload.get("fallback") or {}
    if not isinstance(fb, dict) or not str(fb.get("key") or "").strip():
        raise ValueError("兜底工艺缺少编码(key)")
    if str(fb.get("key")).strip() in keys:
        raise ValueError("兜底工艺编码与规则重复")
    if not isinstance(fb.get("params", {}), dict):
        raise ValueError("兜底工艺的 params 必须是 JSON 对象")
    out = dict(payload)
    out["rules"] = [dict(r, key=str(r["key"]).strip(), label=str(r["label"]).strip()) for r in payload["rules"]]
    out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(PROCESS_TYPES_FILE, out)
    return PROCESS_TYPES_FILE


def reset_process_types():
    d = _read_json(PROCESS_TYPES_DEFAULT_FILE, {})
    if not isinstance(d.get("rules"), list) or not d.get("fallback"):
        d = json.loads(json.dumps(_DEFAULT_PROCESS_TYPES))
    _write_json(PROCESS_TYPES_FILE, d)
    return d


def save_pack_capacity(values):
    """只改 PK.params.capacity（前台公开调用，不开放其他配置）。
    顶层沿用旧字段 shift_hours / shift_mode / std_manning / start_time；
    阶段 49 新增 by_mode：{包装方式: 同名字段}，三条包装线各有独立人力池与出勤窗口。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    if pk is None:
        raise ValueError("工艺配置缺少 PK 规则，无法保存包装产能参数")
    params = pk.setdefault("params", {})
    cap = params.setdefault("capacity", {})
    src = values or {}

    def _apply(target, s):
        if "shift_hours" in s:
            try:
                h = float(s["shift_hours"])
                if not (0.5 <= h <= 24):
                    raise ValueError("单班出勤小时需在 0.5 ~ 24 之间")
                target["shift_hours"] = h
            except (TypeError, ValueError) as ex:
                raise ValueError("单班出勤小时必须是 0.5 ~ 24 的数字") from ex
        if "shift_mode" in s:
            mode = str(s["shift_mode"] or "SINGLE").upper()
            if mode not in ("SINGLE", "DOUBLE"):
                raise ValueError("出勤班次只能是 SINGLE（单班）或 DOUBLE（双班）")
            target["shift_mode"] = mode
        if "std_manning" in s:
            try:
                n = int(float(s["std_manning"]))
                if not (1 <= n <= 500):
                    raise ValueError("标准配员人数需在 1 ~ 500 之间")
                target["std_manning"] = n
            except (TypeError, ValueError) as ex:
                raise ValueError("标准配员人数必须是 1 ~ 500 的整数") from ex
        if "start_time" in s:
            st = str(s["start_time"] or "08:00")
            try:
                hh, mm = [int(x) for x in st.split(":")[:2]]
                if not (0 <= hh <= 23 and 0 <= mm <= 59):
                    raise ValueError
                target["start_time"] = "%02d:%02d" % (hh, mm)
            except (ValueError, IndexError):
                raise ValueError("上班时间格式应为 HH:MM（如 08:00）")
        if "enabled" in s:
            target["enabled"] = bool(s["enabled"])
        # 阶段77：关联出勤班组。关联后包装排产读该班组的班次时段/单双班/出勤日历，
        # 顶层的 start_time/shift_hours/shift_mode/calendar 仅作未关联时的兜底。
        if "team" in s:
            team = str(s["team"] or "").strip()
            if len(team) > 50:
                raise ValueError("关联班组名称不能超过 50 字")
            target["team"] = team
        # 阶段54：总日历 + 班组日历。follow_global=true 的班组继承总日历规则，
        # 只追加自己的节假日/补班日；false 时用本组 mode/weekly/monthly 规则。
        # 优先级：班组补班 > 班组放假 > 总日历补班 > 总日历放假 > 基础周/月规则。
        if "calendar" in s and s["calendar"] is not None:
            cs = s["calendar"]
            if not isinstance(cs, dict):
                raise ValueError("calendar 必须是对象")
            cal = dict(target.get("calendar") or {})
            if "follow_global" in cs:
                cal["follow_global"] = bool(cs["follow_global"])
            follow = bool(cal.get("follow_global", False))
            if "mode" in cs:
                mode = str(cs["mode"] or "WEEKLY").upper()
                if mode not in ("WEEKLY", "MONTHLY", "INHERIT"):
                    raise ValueError("出勤日历模式只能是 WEEKLY（每周）或 MONTHLY（每月日期）")
                if mode == "INHERIT":     # 页面「跟随总日历」的别名
                    cal["follow_global"], follow = True, True
                else:
                    cal["mode"] = mode
                    if "follow_global" not in cs:
                        cal["follow_global"] = False
                        follow = False
            cur_mode = str(cal.get("mode") or "WEEKLY").upper()
            if "workdays_per_week" in cs:
                try:
                    n = int(cs["workdays_per_week"])
                    if not (1 <= n <= 7):
                        raise ValueError
                    cal["workdays_per_week"] = n
                    cal["weekly_days"] = list(range(n))
                    cal["monthly_dates"] = []   # 切回按周时清掉旧的每月日期，避免残留
                except (TypeError, ValueError) as ex:
                    raise ValueError("每周出勤天数需为 1~7 的整数") from ex
            if "monthly_dates" in cs:
                md = cs["monthly_dates"]
                if isinstance(md, str):
                    # 接受 "1,2,3,5-9" 形式
                    parts, dates = str(md).replace("，", ",").split(","), []
                    for p in parts:
                        p = p.strip()
                        if not p:
                            continue
                        try:
                            if "-" in p:
                                a, b = [int(x) for x in p.split("-", 1)]
                                dates.extend(range(a, b + 1))
                            else:
                                dates.append(int(p))
                        except ValueError as ex:
                            raise ValueError("每月出勤日期格式错误：%s" % p) from ex
                    md = dates
                if not isinstance(md, list):
                    raise ValueError("每月出勤日期必须是列表或逗号分隔的日号")
                try:
                    md = sorted({max(1, min(31, int(x))) for x in md})
                except (TypeError, ValueError) as ex:
                    raise ValueError("每月出勤日期必须是 1~31 的日号") from ex
                # 允许空列表表示清空（切回按周时）；是否必填由下方 cur_mode 校验决定
                cal["monthly_dates"] = md
            for field, label in (("holidays", "放假日"), ("makeups", "补班日")):
                if field in cs:
                    try:
                        cal[field] = workcal.fmt_dates(workcal.parse_dates(cs[field], label))
                    except ValueError as ex:
                        raise ValueError(str(ex)) from ex
            if cur_mode == "MONTHLY" and not follow and not cal.get("monthly_dates"):
                raise ValueError("按月出勤需先填写每月出勤日期")
            # 同一天既放假又补班时按补班处理，配置里清掉冗余的放假日
            if cal.get("holidays") and cal.get("makeups"):
                mk = set(workcal.parse_dates(cal["makeups"]))
                cal["holidays"] = workcal.fmt_dates(
                    [d for d in workcal.parse_dates(cal["holidays"]) if d not in mk])
            cal.setdefault("mode", "WEEKLY")
            cal.setdefault("workdays_per_week", 6)
            cal.setdefault("weekly_days", list(range(int(cal["workdays_per_week"]))))
            cal.setdefault("monthly_dates", [])
            cal.setdefault("follow_global", False)
            target["calendar"] = cal
        target.setdefault("enabled", True)
        target.setdefault("start_time", "08:00")
        return target

    _apply(cap, src)
    if "by_mode" in src:
        bm = src["by_mode"]
        if not isinstance(bm, dict):
            raise ValueError("by_mode 必须是对象：{包装方式: 产能参数}")
        out = cap.setdefault("by_mode", {})
        for name, vals in bm.items():
            key = str(name or "").strip()
            if not key or len(key) > 50:
                raise ValueError("包装方式名称不能为空且不超过 50 字")
            if not isinstance(vals, dict):
                raise ValueError("包装方式「%s」的产能参数必须是对象" % key)
            out[key] = _apply(dict(out.get(key) or {}), vals)
    params["capacity"] = cap
    if "exclude_forecast" in src:
        params["exclude_forecast"] = bool(src["exclude_forecast"])
    if "finish_ahead_days" in src:
        try:
            ahead = int(float(src["finish_ahead_days"]))
            if not (0 <= ahead <= 30):
                raise ValueError
        except (TypeError, ValueError) as ex:
            raise ValueError("包装完工提前期需为 0 ~ 30 的整数（N-2 填 2）") from ex
        params["finish_ahead_days"] = ahead
    # 阶段91/93：内部物流转移时间（前道完工→包装启动的天数），支持小数（如 0.5 天）
    if "pack_lead_days" in src:
        try:
            pl = float(src["pack_lead_days"])
            if not (0 <= pl <= 30):
                raise ValueError
        except (TypeError, ValueError) as ex:
            raise ValueError("内部物流转移时间需为 0 ~ 30 的数字（可填 0.5）") from ex
        params["pack_lead_days"] = pl
    # 阶段92：包装生产天数折算上限（异常工时保护，0~30）
    if "pack_workdays_max" in src:
        try:
            wm = int(float(src["pack_workdays_max"]))
            if not (0 <= wm <= 30):
                raise ValueError
        except (TypeError, ValueError) as ex:
            raise ValueError("包装生产天数上限需为 0 ~ 30 的整数") from ex
        params["pack_workdays_max"] = wm
    # 阶段94：顶层成品计划开工按「未发数量×单件工时」倒推的参数
    if "mrp_top_worktime" in src:
        params["mrp_top_worktime"] = bool(src["mrp_top_worktime"])
    if "top_workday_hours" in src:
        try:
            wh = float(src["top_workday_hours"])
            if not (0.5 <= wh <= 24):
                raise ValueError
        except (TypeError, ValueError) as ex:
            raise ValueError("每班工作小时需为 0.5 ~ 24 的数字") from ex
        params["top_workday_hours"] = wh
    if "top_worktime_max_days" in src:
        try:
            tm = float(src["top_worktime_max_days"])
            if not (0 <= tm <= 365):
                raise ValueError
        except (TypeError, ValueError) as ex:
            raise ValueError("顶层工时折算天数上限需为 0 ~ 365 的数字") from ex
        params["top_worktime_max_days"] = tm
    save_process_types(cfg)
    return cap


def finish_ahead_days():
    """通用参数「包装完工提前期」：包装 N-2 与 MRP 取货日期口径共用，默认 2，范围 0~30。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    try:
        return max(0, min(30, int(float(params.get("finish_ahead_days", 2) or 0))))
    except (TypeError, ValueError):
        return 2


def pack_lead_days():
    """阶段91/93：通用参数「内部物流转移时间/包装启动提前期」（默认 1 天，支持小数如 0.5）。
    口径（用户 2026-11-27）：包装的启动生产日期 = 前道（焊接等）完工日期 + 本提前期。
    即前道子件交期 = 包装完工日 − 本提前期；仅对进入包装计划的顶层成品的直接子件生效，
    多级 BOM 向下展开不重复扣减。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    try:
        return max(0.0, min(30.0, float(params.get("pack_lead_days", 1) or 0)))
    except (TypeError, ValueError):
        return 1


def pack_workdays_max():
    """阶段92：包装生产天数折算上限（默认 30 天，0~30）。
    包装工时（qty×SPH/PY/60 小时）按班制日可用分钟折算成占用天数，
    异常工时（如 SPH 录入错误）会撑爆交期，用此上限截断保护。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    try:
        return max(0, min(30, int(float(params.get("pack_workdays_max", 30) or 0))))
    except (TypeError, ValueError):
        return 30


def mrp_top_worktime():
    """阶段94：顶层成品计划开工是否按「未发数量×单件工时」倒推（默认开）。
    关掉则回退旧的固定提前期(UDA1)口径。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    return bool(params.get("mrp_top_worktime", True))


def top_workday_hours():
    """阶段94：顶层工时折算用的每班工作小时（默认 8，0.5~24）。
    工时天数 = 未发数量 × 单件节拍(秒) ÷ 3600 ÷ 每班小时。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    try:
        return max(0.5, min(24.0, float(params.get("top_workday_hours", 8) or 8)))
    except (TypeError, ValueError):
        return 8.0


def top_worktime_max_days():
    """阶段94：顶层工时折算天数上限（默认 365 天），防异常节拍撑爆开工日。"""
    cfg = load_process_types()
    pk = next((r for r in cfg.get("rules") or [] if str(r.get("key") or "").upper() == "PK"), None)
    params = (pk or {}).get("params") or {}
    try:
        return max(0.0, min(365.0, float(params.get("top_worktime_max_days", 365) or 365)))
    except (TypeError, ValueError):
        return 365.0


def classify_process(cfg, area_name="", center_name="", op_name=""):
    """按配置顺序匹配区域/工作中心/工序关键字，返回首个命中的工艺定义。
    只做分类，不在此施加任何排产限制；限制由引擎在排程时按 params 读取。"""
    fields = {
        "area_keywords": str(area_name or ""),
        "work_center_keywords": str(center_name or ""),
        "op_keywords": str(op_name or ""),
    }
    for r in cfg.get("rules") or []:
        hit = any(str(k).strip() and str(k).strip() in fields.get(f, "")
                  for f in fields for k in (r.get(f) or []))
        if hit:
            return {"key": r["key"], "label": r["label"],
                    "color": r.get("color") or "#777777", "params": r.get("params") or {}}
    fb = cfg.get("fallback") or _DEFAULT_PROCESS_TYPES["fallback"]
    return {"key": fb["key"], "label": fb["label"],
            "color": fb.get("color") or "#777777", "params": fb.get("params") or {}}


# ---------------- 出勤日历（总日历 + 车间 + 多时段） ----------------
SCHEME_NAMES = ("方案1", "方案2", "方案3", "方案4")
DEFAULT_SCHEME = "方案1"


def scheme_list(plan=None):
    """出勤方案名列表（固定4方案；老配置返回空表示单套）。"""
    d = plan if isinstance(plan, dict) else _read_json(CALENDAR_PLAN_FILE, {})
    ss = d.get("schemes")
    if not isinstance(ss, dict) or not ss:
        return []
    return [s for s in SCHEME_NAMES if s in ss] or sorted(ss.keys())


def scheme_labels(plan=None):
    """方案显示名映射 {内部key: 自定义名}；未自定义的回退为 key 本身。

    内部 key 固定为 方案1~4（不随改名变动），保证 APS 批次/缓存/接口参数稳定；
    用户看到的名称存 scheme_labels，前后台显示一律走此映射。
    """
    d = plan if isinstance(plan, dict) else _read_json(CALENDAR_PLAN_FILE, {})
    labels = d.get("scheme_labels")
    out = {}
    for key in SCHEME_NAMES:
        v = labels.get(key) if isinstance(labels, dict) else None
        out[key] = str(v).strip() if v and str(v).strip() else key
    return out


def save_scheme_labels(labels):
    """保存方案自定义名称；只接受 方案1~4 的 key，名称非空且互不重复。"""
    if not isinstance(labels, dict):
        raise ValueError("格式错误：方案名称必须是对象")
    out = {}
    seen = set()
    for key in SCHEME_NAMES:
        name = str(labels.get(key) or "").strip() or key
        if name in seen:
            raise ValueError("方案名称不能重复：" + name)
        seen.add(name)
        out[key] = name
    cur = load_calendar_plan()
    cur["scheme_labels"] = out
    cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(CALENDAR_PLAN_FILE, cur)
    return out


def scheme_plan(plan, name):
    """取某个方案的单套配置；不存在回退 active_scheme 或第一个方案。"""
    d = plan or {}
    ss = d.get("schemes")
    if not isinstance(ss, dict) or not ss:
        return d  # 老单套/月度：整个配置即一份
    name = str(name or "")
    if name in ss and isinstance(ss[name], dict):
        return ss[name]
    active = str(d.get("active_scheme") or "")
    if active in ss and isinstance(ss[active], dict):
        return ss[active]
    return ss[sorted(ss.keys())[0]]


def load_calendar_plan():
    """读取出勤日历配置；文件缺失/损坏回落到内置默认模板。
    支持三种结构（新→旧）：
    - 方案版：{schemes:{方案1..4:{global,shops,...}}, active_scheme}
    - 月度版：{months:{YYYY-MM:{...}}, active_month}
    - 老单套：{global, shops, ...}
    """
    d = _read_json(CALENDAR_PLAN_FILE, {})
    ss = d.get("schemes")
    if isinstance(ss, dict) and ss:
        if any(isinstance(s, dict) and isinstance(s.get("global"), dict)
               and isinstance(s.get("shops"), list) for s in ss.values()):
            return d
        d = _read_json(CALENDAR_PLAN_DEFAULT_FILE, {})
    else:
        months = d.get("months")
        if isinstance(months, dict) and months:
            if any(isinstance(m, dict) and isinstance(m.get("global"), dict)
                   and isinstance(m.get("shops"), list) for m in months.values()):
                return d
            d = _read_json(CALENDAR_PLAN_DEFAULT_FILE, {})
        elif not isinstance(d.get("global"), dict) or not isinstance(d.get("shops"), list):
            d = _read_json(CALENDAR_PLAN_DEFAULT_FILE, {})
    return d


def _validate_month(m):
    """校验单月配置 {global, shifts, shops, work_center_cal}。"""
    if not isinstance(m, dict):
        raise ValueError("月份配置必须是对象")
    if not isinstance(m.get("global"), dict):
        raise ValueError("格式错误：global 必须是对象")
    if not isinstance(m.get("shops"), list):
        raise ValueError("格式错误：shops 必须是数组")
    # 班次列表 shifts[]：{name,on,off,breaks}
    shifts = m.get("shifts")
    if shifts is not None and not isinstance(shifts, list):
        raise ValueError("格式错误：shifts 必须是数组")
    def _check_periods(obj, label, allow_inherit):
        v = obj.get("shift_periods")
        if v is None:
            return
        if not isinstance(v, list):
            raise ValueError(f"{label} 的 shift_periods 必须是数组")
        def _day_ok(x):
            s = str(x or "")
            return len(s) == 10 and s[4] == '-' and s[7] == '-' and \
                s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit()
        modes = ("INHERIT", "SINGLE", "DOUBLE") if allow_inherit else ("SINGLE", "DOUBLE")
        for k, p in enumerate(v):
            if not isinstance(p, dict):
                raise ValueError(f"{label} 的第 {k+1} 个班制时间段必须是对象")
            a, b = str(p.get("from") or ""), str(p.get("to") or "")
            if not _day_ok(a) or not _day_ok(b) or b < a:
                raise ValueError(f"{label} 的第 {k+1} 个班制时间段日期非法（应为 YYYY-MM-DD，且结束≥开始）")
            if str(p.get("shift_mode") or "").upper() not in modes:
                raise ValueError(f"{label} 的第 {k+1} 个班制时间段 shift_mode 只能是 {' / '.join(modes)}")
            if p.get("shifts") is not None and not isinstance(p["shifts"], list):
                raise ValueError(f"{label} 的第 {k+1} 个班制时间段 shifts 必须是数组")
    snames = set()
    for sh in shifts or []:
        if not isinstance(sh, dict):
            raise ValueError("班次必须是对象")
        sn = str(sh.get("name") or "").strip()
        if not sn:
            raise ValueError("班次缺少名称")
        if sn in snames:
            raise ValueError(f"班次名称重复：{sn}")
        snames.add(sn)
        brs = sh.get("breaks")
        if brs is not None and not isinstance(brs, list):
            raise ValueError(f"班次 {sn} 的 breaks 必须是数组")
    names = set()
    for i, s in enumerate(m["shops"]):
        if not isinstance(s, dict):
            raise ValueError(f"第 {i+1} 个车间不是对象")
        name = str(s.get("name") or "").strip()
        if not name:
            raise ValueError(f"第 {i+1} 个车间缺少名称")
        if name in names:
            raise ValueError(f"车间名称重复：{name}")
        names.add(name)
        for f in ("areas", "work_centers", "shifts"):
            if f in s and not isinstance(s[f], list):
                raise ValueError(f"车间 {name} 的 {f} 必须是数组")
        if str(s.get("shift_mode") or "SINGLE") not in ("SINGLE", "DOUBLE"):
            raise ValueError(f"车间 {name} 的 shift_mode 只能是 SINGLE 或 DOUBLE")
        _check_periods(s, f"车间 {name}", False)
        cal = s.get("calendar") or {}
        if cal and not isinstance(cal, dict):
            raise ValueError(f"车间 {name} 的 calendar 必须是对象")
        # 时段字段校验
        for f in ("slots",):
            v = (cal.get(f) if isinstance(cal, dict) else None)
            if v is not None and not isinstance(v, list):
                raise ValueError(f"车间 {name} 的 {f} 必须是数组")
        # 班组 teams[]：车间下挂班组，绑定工作中心；可单独配班制/挂班次/时段（阶段 68）
        teams = s.get("teams")
        if teams is not None and not isinstance(teams, list):
            raise ValueError(f"车间 {name} 的 teams 必须是数组")
        tnames = set()
        for j, t in enumerate(teams or []):
            if not isinstance(t, dict):
                raise ValueError(f"车间 {name} 的第 {j+1} 个班组不是对象")
            tn = str(t.get("name") or "").strip()
            if not tn:
                raise ValueError(f"车间 {name} 的第 {j+1} 个班组缺少名称")
            if tn in tnames:
                raise ValueError(f"车间 {name} 内班组名称重复：{tn}")
            tnames.add(tn)
            twcs = t.get("work_centers")
            if twcs is not None and not isinstance(twcs, list):
                raise ValueError(f"班组 {tn} 的 work_centers 必须是数组")
            mode = str(t.get("shift_mode") or "INHERIT").upper()
            if mode not in ("INHERIT", "SINGLE", "DOUBLE"):
                raise ValueError(f"班组 {tn} 的 shift_mode 只能是 INHERIT / SINGLE / DOUBLE")
            tshifts = t.get("shifts")
            if tshifts is not None and not isinstance(tshifts, list):
                raise ValueError(f"班组 {tn} 的 shifts 必须是数组")
            tcal = t.get("calendar")
            if tcal is not None and not isinstance(tcal, dict):
                raise ValueError(f"班组 {tn} 的 calendar 必须是对象")
            tslots = (tcal or {}).get("slots")
            if tslots is not None and not isinstance(tslots, list):
                raise ValueError(f"班组 {tn} 的 slots 必须是数组")
            _check_periods(t, f"班组 {name}/{tn}", True)
    # 同一工作中心被多个出勤不同的班组负责时，指定哪个班组为主
    wc_primary = m.get("wc_team_primary")
    if wc_primary is not None and not isinstance(wc_primary, dict):
        raise ValueError("格式错误：wc_team_primary 必须是对象")
    # 工作中心出勤时段配置 work_center_cal：{工作中心名: {inherit, calendar}}
    wccal = m.get("work_center_cal")
    if wccal is not None and not isinstance(wccal, dict):
        raise ValueError("格式错误：work_center_cal 必须是对象")
    for wcname, wc in (wccal or {}).items():
        if not isinstance(wc, dict):
            raise ValueError(f"工作中心 {wcname} 的配置必须是对象")
        wc_slots = (wc.get("calendar") or {}).get("slots") if isinstance(wc.get("calendar"), dict) else None
        if wc_slots is not None and not isinstance(wc_slots, list):
            raise ValueError(f"工作中心 {wcname} 的 slots 必须是数组")
    gslots = m["global"].get("slots")
    if gslots is not None and not isinstance(gslots, list):
        raise ValueError("总日历的 slots 必须是数组")


def save_calendar_plan(payload, scheme=None):
    """保存出勤日历配置（后台配置页调用）。支持三种结构：
    - 方案版：payload 含 schemes，保存全部方案；
    - 方案版 + scheme 参数：payload 是单个方案的单套配置，写入 schemes[scheme]；
    - 月度版/老单套：原逻辑，向后兼容。
    """
    if not isinstance(payload, dict):
        raise ValueError("格式错误：配置必须是对象")
    cur = load_calendar_plan()
    ss = cur.get("schemes")
    # 情形1：整包方案结构保存
    if isinstance(payload.get("schemes"), dict) and payload["schemes"]:
        import re as _re
        out = dict(payload)
        for name, one in payload["schemes"].items():
            if name not in SCHEME_NAMES:
                raise ValueError(f"方案名错误：{name}（应为 方案1~方案4）")
            _validate_month(one)
        active = str(payload.get("active_scheme") or "")
        if active and active not in payload["schemes"]:
            raise ValueError(f"当前方案 {active} 不在 schemes 中")
        out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_json(CALENDAR_PLAN_FILE, out)
        return CALENDAR_PLAN_FILE
    # 情形2：单方案保存（前端在方案版下按 ?scheme= 提交单套配置）
    if scheme and isinstance(ss, dict) and ss:
        name = str(scheme)
        if name not in SCHEME_NAMES:
            raise ValueError(f"方案名错误：{name}（应为 方案1~方案4）")
        _validate_month(payload)
        out = dict(cur)
        out["schemes"] = dict(ss)
        out["schemes"][name] = dict(payload)
        out["active_scheme"] = str(payload.get("active_scheme") or cur.get("active_scheme") or name)
        out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_json(CALENDAR_PLAN_FILE, out)
        return CALENDAR_PLAN_FILE
    # 情形3：月度版/老单套（兼容）
    months = payload.get("months")
    if isinstance(months, dict) and months:
        import re as _re
        for key, m in months.items():
            if not _re.match(r"^\d{4}-\d{2}$", str(key)):
                raise ValueError(f"月份格式错误：{key}（应为 YYYY-MM）")
            _validate_month(m)
        active = str(payload.get("active_month") or "")
        if active and active not in months:
            raise ValueError(f"当前月 {active} 不在 months 中")
    else:
        _validate_month(payload)
    out = dict(payload)
    out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(CALENDAR_PLAN_FILE, out)
    return CALENDAR_PLAN_FILE


def reset_calendar_plan():
    d = _read_json(CALENDAR_PLAN_DEFAULT_FILE, {})
    cur = _read_json(CALENDAR_PLAN_FILE, {})
    # 方案版重置：4 个方案都恢复默认，结构与当前保持一致（不再退化成老单套）
    if isinstance(cur.get("schemes"), dict) and cur["schemes"]:
        one = {k: v for k, v in d.items() if k not in ("months", "active_month", "schemes", "active_scheme", "updated_at")}
        out = {
            "note": "出勤方案化：4套独立方案，默认方案1；已恢复默认。",
            "active_scheme": DEFAULT_SCHEME,
            "schemes": {name: dict(one) for name in SCHEME_NAMES},
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _write_json(CALENDAR_PLAN_FILE, out)
        return out
    _write_json(CALENDAR_PLAN_FILE, d)
    return d


# ---------------- 异常日历（模具维修 / 工位异常期间禁排） ----------------
# 结构：{records:[{id,type:MOLD|WC,target:模具GID|PMBF_WORK_CELL工位NAME,wc?:所属工作中心名,from,to,reason,source,external_ref}]}
# 与出勤日历、包装日历完全独立；外部系统可通过 /api/exception-calendar/import 推送。
EXCEPTION_TYPES = ("MOLD", "WC")


def _valid_exception_day(s):
    s = str(s or "")
    return len(s) == 10 and s[4] == '-' and s[7] == '-' and \
        s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit()


def _validate_exception_calendar(payload):
    if not isinstance(payload, dict):
        raise ValueError("格式错误：异常日历配置必须是对象")
    recs = payload.get("records")
    if recs is not None and not isinstance(recs, list):
        raise ValueError("格式错误：records 必须是数组")
    seen = set()
    for i, r in enumerate(recs or []):
        if not isinstance(r, dict):
            raise ValueError(f"第 {i+1} 条异常记录必须是对象")
        typ = str(r.get("type") or "").upper()
        if typ not in EXCEPTION_TYPES:
            raise ValueError(f"第 {i+1} 条异常记录 type 只能是 MOLD / WC")
        target = str(r.get("target") or "").strip()
        if not target:
            raise ValueError(f"第 {i+1} 条异常记录缺少 target")
        a, b = str(r.get("from") or ""), str(r.get("to") or "")
        if not _valid_exception_day(a) or not _valid_exception_day(b) or b < a:
            raise ValueError(f"第 {i+1} 条异常记录日期非法（应为 YYYY-MM-DD，且结束≥开始）")
        src = str(r.get("source") or "manual").lower()
        if src not in ("manual", "external"):
            raise ValueError(f"第 {i+1} 条异常记录 source 只能是 manual / external")
        # 幂等键：类型+目标+起止+外部单号（手工记录 external_ref 为空时用 id 兜底）
        key = (typ, target, a, b, str(r.get("external_ref") or r.get("id") or ""))
        if key in seen:
            raise ValueError(f"第 {i+1} 条异常记录重复（同类型/目标/日期/单号）")
        seen.add(key)
    if payload.get("enabled") is not None and not isinstance(payload["enabled"], bool):
        raise ValueError("格式错误：enabled 必须是布尔值")


def load_exception_calendar():
    """读异常日历配置；文件缺失/损坏回落到内置默认（空记录）。"""
    d = _read_json(EXCEPTION_CALENDAR_FILE, {})
    if not isinstance(d.get("records"), list):
        d = _read_json(EXCEPTION_CALENDAR_DEFAULT_FILE, {})
    return d


def save_exception_calendar(payload):
    _validate_exception_calendar(payload)
    out = dict(payload)
    out.setdefault("version", 1)
    out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(EXCEPTION_CALENDAR_FILE, out)
    return EXCEPTION_CALENDAR_FILE


def reset_exception_calendar():
    d = _read_json(EXCEPTION_CALENDAR_DEFAULT_FILE, {})
    _write_json(EXCEPTION_CALENDAR_FILE, d)
    return d


def load_attendance_config():
    """考勤系统数据库连接配置；缺键用内置默认值补全，环境变量可覆盖（与同步工具一致）。"""
    d = dict(ATTENDANCE_DEFAULTS)
    d.update(_read_json(ATTENDANCE_FILE, {}))
    for k in ("host", "db", "user", "password"):
        env = "ATT_" + k.upper()
        if os.getenv(env):
            d[k] = os.environ[env]
    return {k: str(d.get(k, "")) for k in ATTENDANCE_KEYS}


def save_attendance_config(values):
    """保存考勤数据库连接参数。host/db/user/password 必填，note 可空。"""
    out = {}
    for k in ("host", "db", "user", "password"):
        v = str(values.get(k, "")).strip()
        if not v:
            raise ValueError("考勤数据库 %s 不能为空" % k)
        out[k] = v
    out["note"] = str(values.get("note") or ATTENDANCE_DEFAULTS["note"])
    _write_json(ATTENDANCE_FILE, out)
    return ATTENDANCE_FILE


def calendar_shop_maps():
    """出勤日历「车间 → 工作中心/区域」反查映射（api/analysis 共用，避免循环依赖）。

    兼容月度结构（取 active_month，否则取首月）与老单套结构。
    返回 (工作中心名 -> 车间名, 区域名 -> 车间名, 全部车间名有序列表)。
    """
    plan = load_calendar_plan()
    conf = scheme_plan(plan, plan.get("active_scheme"))  # 方案版取 active_scheme；月度/单套取自身
    months = conf.get("months") if isinstance(conf, dict) else None
    if isinstance(months, dict) and months:
        month = str(plan.get("active_month") or "")
        conf = months.get(month) or next(iter(months.values()))
    by_wc, by_area, shops_all = {}, {}, []
    for shop in (conf.get("shops") or []) if isinstance(conf, dict) else []:
        name = str(shop.get("name") or "")
        if not name:
            continue
        shops_all.append(name)
        for wc in shop.get("work_centers") or []:
            by_wc.setdefault(str(wc), name)
        for area in shop.get("areas") or []:
            by_area.setdefault(str(area), name)
    return by_wc, by_area, sorted(set(shops_all))


def ensure_dirs():
    for d in (DATA_DIR, RAW_DIR, STATIC_DIR, CONFIG_DIR):
        os.makedirs(d, exist_ok=True)


admin_init()
apply_server()
