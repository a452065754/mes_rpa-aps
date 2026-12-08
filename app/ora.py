"""MES Oracle 只读查询封装（JDK8 + ojdbc6）。

python-oracledb 的 thin 模式连不上这台 11g，因此统一走 OraQuery.java。
对外只提供 SELECT；表/字段元数据带短时缓存，供页面下拉使用。
"""
import os
import subprocess
import time

from app import config


class OraError(RuntimeError):
    pass


def query(sql, timeout=180):
    cmd = [
        config.MES_JDK, "-Dfile.encoding=UTF-8",
        "-cp", config.MES_OJDBC + ";" + config.CLASSES_DIR,
        "OraQuery", sql,
    ]
    # 后台【服务器配置】改的是 config 内存值；OraQuery.java 读环境变量，
    # 因此每次查询显式把当前配置传进去，做到不重启即生效。
    env = os.environ.copy()
    env.update({
        "MES_ORACLE_HOST": str(config.MES_HOST),
        "MES_ORACLE_PORT": str(config.MES_PORT),
        "MES_ORACLE_SERVICE": str(config.MES_SERVICE),
        "MES_ORACLE_USER": str(config.MES_USER),
        "MES_ORACLE_PASS": str(config.MES_PASS),
    })
    out = subprocess.check_output(
        cmd, cwd=config.TOOLS_DIR, text=True, env=env,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    lines = [ln for ln in out.splitlines() if ln and not ln.startswith("--")]
    if not lines:
        return [], []
    cols = lines[0].split("\t")
    # OraQuery.java 按行输出 \t 分隔；个别表的列名/值含换行会把一行拆成多段，
    # 造成某些行列数不足首行（如 USM_EXCEPTION_MJ.CREATE_ID）。统一补齐到 cols 长度，
    # 避免下游按索引取值时 IndexError；多余列则截断，保证每行都是严格的 cols 列。
    n = len(cols)
    rows = []
    for ln in lines[1:]:
        parts = [None if v == "NULL" else v for v in ln.split("\t")]
        if len(parts) < n:
            parts += [""] * (n - len(parts))
        elif len(parts) > n:
            parts = parts[:n]
        rows.append(parts)
    return cols, rows


_meta = {"at": 0.0, "tables": None, "fields": None}
CACHE_SECONDS = 300


def tables(keyword=""):
    if _meta["tables"] is None or time.time() - _meta["at"] > CACHE_SECONDS:
        _, rows = query("SELECT TABLE_NAME FROM USER_TABLES ORDER BY TABLE_NAME")
        _meta["tables"] = [r[0] for r in rows if r and r[0]]
        _meta["at"] = time.time()
    kw = (keyword or "").strip().upper()
    return [t for t in _meta["tables"] if not kw or kw in t.upper()]


def fields(table):
    """返回 [{name, type}]，table 需为 Oracle 真实表名。"""
    if not table or not table.replace(".", "").replace("_", "").isalnum():
        raise OraError("非法表名: " + str(table))
    _, rows = query(
        "SELECT COLUMN_NAME,DATA_TYPE,DATA_LENGTH FROM USER_TAB_COLUMNS "
        f"WHERE TABLE_NAME='{table.upper()}' ORDER BY COLUMN_ID"
    )
    return [{"name": r[0], "type": r[1] + ("(" + str(r[2]) + ")" if r[2] else "")} for r in rows if r and r[0]]


def all_fields():
    """一次性拉全库字段，页面按表索引，避免 N 次查询。"""
    if _meta["fields"] is None or time.time() - _meta["at"] > CACHE_SECONDS:
        _, rows = query(
            "SELECT TABLE_NAME,COLUMN_NAME,DATA_TYPE FROM USER_TAB_COLUMNS ORDER BY TABLE_NAME,COLUMN_ID"
        )
        d = {}
        for r in rows:
            # 跳过被换行拆出的续行（表名带前导空格且无类型），避免生成假表名
            if len(r) < 3 or not r[0] or not r[1] or str(r[0]).startswith(" "):
                continue
            d.setdefault(r[0], []).append({"name": r[1], "type": r[2] or ""})
        _meta["fields"] = d
        _meta["at"] = time.time()
    return _meta["fields"]


def clear_cache():
    _meta["tables"] = None
    _meta["fields"] = None
    _meta["at"] = 0.0
