# -*- coding: utf-8 -*-
"""异常日历（阶段 72）。

用途：模具维修 / 工位异常期间禁止安排生产；工位异常时自动切到非默认工艺的
其他工作中心路线，无可用备选则顺延到异常结束。数据由 config/exception_calendar.json
维护，预留 /api/exception-calendar/import 供外部系统推送。

红线：本模块只服务 APS 排程，与 workcal.py（包装出勤日历）、shiftcal.py（APS 出勤日历）
完全独立，不改两者文件。
"""
import datetime as dt


def records(cfg, enabled_only=True):
    """取有效异常记录列表（规范化字段）。"""
    out = []
    for r in (cfg or {}).get("records") or []:
        if not isinstance(r, dict):
            continue
        if enabled_only and r.get("enabled") is False:
            continue
        typ = str(r.get("type") or "").upper()
        if typ not in ("MOLD", "WC"):
            continue
        tgt = str(r.get("target") or "").strip()
        if not tgt:
            continue
        a, b = str(r.get("from") or ""), str(r.get("to") or "")
        if len(a) != 10 or len(b) != 10 or b < a:
            continue
        try:
            da, db = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
        except ValueError:
            continue
        src = str(r.get("source") or "manual").lower()
        out.append({"id": str(r.get("id") or ""), "type": typ, "target": tgt,
                    "from": a, "to": b, "da": da, "db": db,
                    "reason": str(r.get("reason") or ""), "source": src,
                    "external_ref": str(r.get("external_ref") or "")})
    return out


def active_on(day, recs):
    """某日生效的异常记录。"""
    if isinstance(day, dt.datetime):
        day = day.date()
    return [r for r in recs if r["da"] <= day <= r["db"]]


def blocked_for(day, recs, kind, targets):
    """某日是否因指定类型的异常而禁排。

    kind='MOLD'：targets 为物料关联的模具 GID 集合；
    kind='WC'   ：targets 为该工序用到的工作中心名集合。
    任一目标命中即返回第一条异常记录（供提示）。
    """
    tset = set(str(x) for x in (targets or ()) if str(x))
    if not tset:
        return None
    for r in active_on(day, recs):
        if r["type"] == kind and r["target"] in tset:
            return r
    return None


def first_blocked(recs, kind, targets, start, days=180, workdays_only=None):
    """从 start 起 days 天内第一条命中异常的日期与记录；无则 (None, None)。

    用于「默认工艺工位异常 → 是否切非默认工艺」的快速判定：
    只看未来一段窗口，避免为每条路线跑完整排程。
    """
    if isinstance(start, dt.datetime):
        start = start.date()
    for i in range(max(0, int(days))):
        d = start + dt.timedelta(days=i)
        if workdays_only is not None and not workdays_only(d):
            continue
        hit = blocked_for(d, recs, kind, targets)
        if hit:
            return d, hit
    return None, None


def summary(cfg):
    """配置摘要，写进 aps_run.params 便于前端/校验展示。"""
    rs = records(cfg, enabled_only=True)
    return {"enabled": bool(rs), "count": len(rs),
            "mold": sum(1 for r in rs if r["type"] == "MOLD"),
            "wc": sum(1 for r in rs if r["type"] == "WC"),
            "external": sum(1 for r in rs if r["source"] == "external")}
