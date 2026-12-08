# -*- coding: utf-8 -*-
"""每日自动 MES 快照同步（阶段100）。

设计约束：
- 纯标准库 + 现有 JDK8/ojdbc6 工具链，不新增任何 wheel（Win2012 离线部署）。
- 复用 /api/sync 的同一套导出逻辑；与手动同步共用互斥锁，避免两个 Java 子进程同时写快照。
- 默认**不清除需求批次**：自动同步只刷新基础快照，已提取的订单/MRP/APS 历史不被抹掉。
  （手动点【重新同步】仍保持旧行为：清空需求批次。）
- 日期范围：优先用配置里的 start/end；留空则沿用上次同步的 demand_range；都没有用内置兜底。
- 状态与日志落 data/auto_sync.log + meta 表，重启后不丢。
"""
import datetime
import os
import subprocess
import sys
import threading
import time

from app import config, store, ora

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE = os.path.join(config.DATA_DIR, "auto_sync.log")

# 手动同步与自动同步共用，防止并发跑两个 export_mes.py
SYNC_LOCK = threading.Lock()

_FALLBACK_RANGE = ("2026-01-01", "2026-03-01")
_RETRY_SECONDS = 30 * 60
_CHECK_SECONDS = 30

_log_lock = threading.Lock()
_started = False
_thread = None


def _log(msg):
    line = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " " + str(msg)
    with _log_lock:
        try:
            os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            # 简易封顶：超过 400 行时只留后 200 行
            with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                all_lines = f.readlines()
            if len(all_lines) > 400:
                with open(LOG_FILE, "w", encoding="utf-8") as f:
                    f.writelines(all_lines[-200:])
        except OSError:
            pass


def _day(s):
    s = str(s or "").strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-" and \
       s[:4].isdigit() and s[5:7].isdigit() and s[8:10].isdigit():
        return s
    return ""


def _mes_env():
    """与 api._mes_env 保持一致：后台改服务器后立即生效，显式传给 Java 子进程。"""
    env = os.environ.copy()
    env.update({
        "MES_ORACLE_HOST": str(config.MES_HOST),
        "MES_ORACLE_PORT": str(config.MES_PORT),
        "MES_ORACLE_SERVICE": str(config.MES_SERVICE),
        "MES_ORACLE_USER": str(config.MES_USER),
        "MES_ORACLE_PASS": str(config.MES_PASS),
    })
    return env


def _meta():
    with store.tx() as con:
        return {r["k"]: r["v"] for r in store.rows(con, "SELECT k,v FROM meta")}


def _set_meta(pairs):
    with store.tx() as con:
        for k, v in pairs.items():
            store.set_meta(con, k, "" if v is None else v)


def resolve_range(cfg=None):
    """(start, end)：配置优先，其次上次同步范围，最后内置兜底。"""
    cfg = cfg or config.load_auto_sync()
    start, end = cfg.get("start"), cfg.get("end")
    if start and end and start <= end:
        return start, end
    m = _meta()
    raw = str(m.get("demand_range") or "")
    if "~" in raw:
        a, b = _day(raw.split("~")[0]), _day(raw.split("~")[-1])
        if a and b and a <= b:
            return a, b
    return _FALLBACK_RANGE


def run_once(start, end, clear_demand_batches=False, source="manual"):
    """执行一次 MES 只读快照同步。返回与 /api/sync 相同形状的 dict。

    异常类型：ValueError（日期非法）、TimeoutError（超时）、RuntimeError（进程失败）。
    """
    start, end = _day(start), _day(end)
    if not start or not end:
        raise ValueError("同步日期格式应为 YYYY-MM-DD")
    if start > end:
        raise ValueError("起始日期不能晚于结束日期")

    script = os.path.join(BASE, "tools", "export_mes.py")
    used = f"{config.MES_HOST}:{config.MES_PORT}/{config.MES_SERVICE}"
    try:
        cp = subprocess.run(
            [sys.executable, script, "--start", start, "--end", end],
            text=True, encoding="utf-8", errors="replace", cwd=BASE,
            env=_mes_env(), capture_output=True, timeout=900,
        )
    except subprocess.TimeoutExpired as ex:
        raise TimeoutError("同步超时（15 分钟），快照未更新；请检查服务器网络") from ex
    lines = (cp.stdout or "").splitlines()
    failed = [x for x in lines if "FAILED" in x or "SKIP" in x]
    if cp.returncode != 0:
        detail = (cp.stderr or cp.stdout or "").strip().splitlines()[-5:]
        raise RuntimeError("同步进程失败：" + " | ".join(detail))

    with store.tx() as con:
        if clear_demand_batches:
            # 只保留手动同步的旧行为：快照整表替换后清掉失效的需求批次
            con.execute("DELETE FROM demand_batch")
        meta = {r["k"]: r["v"] for r in store.rows(con, "SELECT k,v FROM meta")}
        counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in store.SNAPSHOT_TABLES}
    ora.clear_cache()
    return {"ok": True, "snapshot_at": meta.get("snapshot_at", ""), "mes": used,
            "counts": counts, "failed": failed, "output": lines[-12:],
            "start": start, "end": end, "source": source}


def status():
    """给页面展示的自动同步状态。"""
    cfg = config.load_auto_sync()
    m = _meta()
    hh, mm = [int(x) for x in cfg["time"].split(":")]
    now = datetime.datetime.now()
    scheduled = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    next_at = scheduled.isoformat(timespec="minutes")
    if now >= scheduled and m.get("auto_sync_ok_day") != now.date().isoformat() and cfg["enabled"]:
        next_at = "今日待执行（补跑）"
    try:
        retry_at = float(m.get("auto_sync_retry_at") or 0)
    except (TypeError, ValueError):
        retry_at = 0
    return {
        "enabled": cfg["enabled"],
        "time": cfg["time"],
        "start": cfg["start"],
        "end": cfg["end"],
        "range": m.get("auto_sync_range") or "",
        "clear_demand_batches": cfg["clear_demand_batches"],
        "catch_up": cfg["catch_up"],
        "last_at": m.get("auto_sync_last_at", ""),
        "last_status": m.get("auto_sync_last_status", ""),
        "last_error": m.get("auto_sync_last_error", ""),
        "last_ok_day": m.get("auto_sync_ok_day", ""),
        "next_at": next_at,
        "retry_at": datetime.datetime.fromtimestamp(retry_at).isoformat(timespec="minutes")
                    if retry_at else "",
        "log": LOG_FILE,
    }


def _loop():
    while True:
        time.sleep(_CHECK_SECONDS)
        try:
            cfg = config.load_auto_sync()
            if not cfg["enabled"]:
                continue
            now = datetime.datetime.now()
            today = now.date().isoformat()
            m = _meta()
            if m.get("auto_sync_ok_day") == today:
                continue
            try:
                retry_at = float(m.get("auto_sync_retry_at") or 0)
            except (TypeError, ValueError):
                retry_at = 0
            if retry_at and time.time() < retry_at:
                continue
            hh, mm = [int(x) for x in cfg["time"].split(":")]
            scheduled = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if now < scheduled:
                continue
            # 非补跑模式只在该分钟的窗口内触发，避免服务在下午启动时突然跑一次
            if not cfg["catch_up"] and now > scheduled + datetime.timedelta(hours=1):
                continue
            if not SYNC_LOCK.acquire(blocking=False):
                continue  # 手动同步正在跑，下一轮再看
            start, end = resolve_range(cfg)
            try:
                result = run_once(start, end,
                                  clear_demand_batches=cfg["clear_demand_batches"],
                                  source="auto")
                _set_meta({
                    "auto_sync_last_at": result["snapshot_at"],
                    "auto_sync_last_status": "ok",
                    "auto_sync_last_error": "",
                    "auto_sync_ok_day": today,
                    "auto_sync_retry_at": "",
                    "auto_sync_range": start + "~" + end,
                })
                _log("自动同步成功 %s~%s，快照 %s" % (start, end, result["snapshot_at"]))
            except Exception as ex:
                _set_meta({
                    "auto_sync_last_at": datetime.datetime.now().isoformat(timespec="seconds"),
                    "auto_sync_last_status": "error",
                    "auto_sync_last_error": str(ex)[:500],
                    "auto_sync_retry_at": str(int(time.time()) + _RETRY_SECONDS),
                    "auto_sync_range": start + "~" + end,
                })
                _log("自动同步失败 %s~%s：%s" % (start, end, ex))
            finally:
                SYNC_LOCK.release()
        except Exception as ex:
            _log("自动同步调度异常：" + str(ex))


def start():
    """服务启动时调用一次；幂等。"""
    global _started, _thread
    if _started:
        return
    _started = True
    _thread = threading.Thread(target=_loop, name="aps-auto-sync", daemon=True)
    _thread.start()
    cfg = config.load_auto_sync()
    _log("调度器已启动：enabled=%s time=%s catch_up=%s" %
         (cfg["enabled"], cfg["time"], cfg["catch_up"]))
