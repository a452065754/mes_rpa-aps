"""字段映射配置：读取 / 保存 / 校验 / 生成取数 SQL。

设计要点：
- fields 的键是本地 SQLite 固定别名，引擎与表结构完全不依赖本配置；
- 用户只改「源表名 + MES 字段名 + 转换 + 过滤条件」，改完重新同步快照即生效；
- 配置存 config/mapping.json，出厂模板 config/mapping.default.json 可随时恢复。
"""
import datetime
import json
import os
import re
import shutil

from app import config, store

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]*(\.[A-Za-z_][A-Za-z0-9_$#]*)?$")
_DANGER = re.compile(r"(;|/\*|\*/|\b(DROP|TRUNCATE|DELETE\s+FROM|UPDATE\s+\w+\s+SET|INSERT\s+INTO|GRANT|ALTER\s+SYSTEM)\b)", re.I)
# custom_sql（复杂取数，如结存口径的 UNION ALL）专用校验：只放行只读 SELECT，禁止分号/DDL/DML。
# hint 注释 /*+ ... */ 允许，故不能复用 _DANGER。
_SQL_DANGER = re.compile(r"(;|\b(DROP|TRUNCATE|DELETE|UPDATE|INSERT|GRANT|REVOKE|ALTER|CREATE|MERGE|CALL|EXEC)\b)", re.I)


def _check_custom_sql(sql):
    s = str(sql or "").strip()
    if not s:
        raise MappingError("custom_sql 为空")
    if not re.match(r"^(SELECT|WITH)\b", s, re.I):
        raise MappingError("custom_sql 必须以 SELECT / WITH 开头")
    if _SQL_DANGER.search(s):
        raise MappingError("custom_sql 含不允许的语句（仅允许只读 SELECT）")
    return s


class MappingError(ValueError):
    pass


def load(use_default=False):
    path = config.MAPPING_DEFAULT_FILE if use_default else config.MAPPING_FILE
    if not os.path.exists(path):
        if use_default:
            raise MappingError("出厂模板不存在: " + path)
        config.ensure_dirs()
        shutil.copyfile(config.MAPPING_DEFAULT_FILE, path)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate(obj):
    if not isinstance(obj, dict) or "tables" not in obj:
        raise MappingError("配置根节点必须包含 tables")
    tables = obj["tables"]
    for t in store.SNAPSHOT_TABLES:
        # 考勤表由 tools/export_attendance.py 独立同步，不在 MES 字段映射里，跳过校验
        if t.startswith("att_"):
            continue
        if t not in tables:
            raise MappingError("缺少快照表配置: " + t)
    for tname, spec in tables.items():
        if not isinstance(spec, dict):
            raise MappingError(f"{tname} 配置格式错误")
        custom = str(spec.get("custom_sql") or "").strip()
        if custom:
            _check_custom_sql(custom)
        src = str(spec.get("source_table") or "").strip()
        # custom_sql 模式下 source_table 仅作展示占位（取数完全走 custom_sql），
        # 允许填占位名；其余表必须是合法表名（允许「表名 别名」形式，如 S0_MRP_SODETAILS S）。
        if not custom:
            head = src.split()[0] if src else ""
            if not _IDENT.match(head):
                raise MappingError(f"{tname} 源表名非法: {src}")
        for key in ("where", "group_by"):
            val = str(spec.get(key) or "")
            if _DANGER.search(val):
                raise MappingError(f"{tname}.{key} 含不允许的语句: {val[:60]}")
        try:
            lim = int(spec.get("limit") or 0)
            if lim < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise MappingError(f"{tname}.limit 必须是非负整数")
        fields = spec.get("fields") or {}
        if not isinstance(fields, dict) or not fields:
            raise MappingError(f"{tname} 未配置任何字段")
        for alias, item in fields.items():
            if not isinstance(item, dict):
                raise MappingError(f"{tname}.{alias} 字段格式错误")
            expr = str(item.get("expr") or "").strip()
            field = str(item.get("field") or "").strip()
            has_const = item.get("const") not in (None, "")
            if not expr and not has_const and not field:
                raise MappingError(f"{tname}.{alias} 必须配置 field / expr / const 之一")
            if field and not _IDENT.match(field):
                raise MappingError(f"{tname}.{alias} 字段名非法: {field}")
            if _DANGER.search(expr):
                raise MappingError(f"{tname}.{alias}.expr 含不允许的语句")
            t = str(item.get("transform") or "")
            if t and t not in (obj.get("transforms") or {}) and t not in (
                "", "NVL0", "NVLBLANK", "DATE", "TRIM", "UPPER"
            ):
                raise MappingError(f"{tname}.{alias} 未知转换: {t}")
    return True


def save(obj):
    validate(obj)
    config.ensure_dirs()
    out = json.loads(json.dumps(obj))
    out["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    if os.path.exists(config.MAPPING_FILE):
        shutil.copyfile(config.MAPPING_FILE, config.MAPPING_FILE + ".bak")
    tmp = config.MAPPING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, config.MAPPING_FILE)
    return config.MAPPING_FILE


def reset():
    config.ensure_dirs()
    shutil.copyfile(config.MAPPING_DEFAULT_FILE, config.MAPPING_FILE)
    return load()


def apply_transform(field, transform):
    t = (transform or "").strip()
    return {
        "": lambda f: f,
        "NVL0": lambda f: f"NVL({f},0)",
        "NVLBLANK": lambda f: f"NVL({f},'')",
        "DATE": lambda f: f"TO_CHAR({f},'YYYY-MM-DD')",
        "TRIM": lambda f: f"TRIM({f})",
        "UPPER": lambda f: f"UPPER({f})",
    }.get(t, lambda f: f)(field)


def build_sql(table_name, spec, start, end):
    """按配置生成一条 Oracle SELECT，列名统一用本地别名。"""
    custom = str(spec.get("custom_sql") or "").strip()
    if custom:
        custom = _check_custom_sql(custom)
        custom = custom.replace("{start}", f"DATE '{start}'").replace("{end}", f"DATE '{end}'")
        cols = tuple(spec["fields"].keys())
        return cols, custom
    cols, exprs = [], []
    for alias, item in spec["fields"].items():
        cols.append(alias)
        expr = str(item.get("expr") or "").strip()
        if expr:
            exprs.append(expr)
        elif item.get("const") not in (None, ""):
            exprs.append(str(item["const"]))
        else:
            exprs.append(apply_transform(str(item.get("field") or "").strip(), item.get("transform")))

    where = str(spec.get("where") or "").strip()
    where = where.replace("{start}", f"DATE '{start}'").replace("{end}", f"DATE '{end}'")
    sql = "SELECT " + ",".join(exprs) + " FROM " + str(spec["source_table"]).strip()
    if where:
        sql += " WHERE " + where
    if str(spec.get("group_by") or "").strip():
        sql += " GROUP BY " + str(spec["group_by"]).strip()
    else:
        limit = int(spec.get("limit") or 0)
        if limit > 0:
            sql += (" AND " if where else " WHERE ") + f"ROWNUM<={limit}"
    return tuple(cols), sql


def build_queries(start, end, mapping=None):
    mapping = mapping or load()
    return {name: build_sql(name, spec, start, end) for name, spec in mapping["tables"].items()}
