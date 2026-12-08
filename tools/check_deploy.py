"""部署自检：在服务器上跑 python tools/check_deploy.py，逐项列出 PASS/WARN/FAIL。

只依赖标准库，未装 fastapi 也能跑完并给出明确报错。
检查项：Python 版本 / 依赖 / 配置文件 / 开发机路径残留 / JDK8+ojdbc6 /
        OraQuery.class / plan.db / 端口 / health / 版本一致性 / Oracle 取数实测。

设计原则：把历次部署踩过的坑都变成一条自动检查，FAIL 时直接给出修复命令。
"""
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

ok_count = 0
fail_count = 0
warn_count = 0
# 绕过系统代理（公司 HTTP_PROXY 会吞掉 127.0.0.1 请求返回 502）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def report(name, ok, detail="", warn=False):
    global ok_count, fail_count, warn_count
    tag = "WARN" if warn else ("PASS" if ok else "FAIL")
    if warn:
        warn_count += 1
    elif ok:
        ok_count += 1
    else:
        fail_count += 1
    print("[%s] %-28s %s" % (tag, name, detail))


def main():
    print("=" * 68)
    print("自动排产服务 部署自检  (%s)" % BASE)
    print("=" * 68)

    # 1. Python 版本
    v = sys.version_info
    report("Python 版本", v.major == 3 and v.minor in (10, 11, 12),
           "%d.%d.%d (推荐 3.10.x；3.13 装不到 Win2012)" % (v.major, v.minor, v.micro))

    # 2. 依赖包
    for pkg in ("fastapi", "uvicorn", "pydantic", "starlette"):
        spec = importlib.util.find_spec(pkg)
        report("依赖 " + pkg, spec is not None, "已安装" if spec else "缺失：pip install -r requirements.txt")

    # 3. 配置文件
    cfg_path = os.path.join(BASE, "config", "server.json")
    cfg = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)
            report("config/server.json", True, "已读取")
        except Exception as ex:
            report("config/server.json", False, "解析失败: %s" % ex)
    else:
        report("config/server.json", False, "缺失：按 server.win2012.json.example 另存")

    # 4. 【坑1】开发机路径残留 —— 本次最大坑：路径还是 F:/00 MES相关/...
    dev_markers = ("F:/00 MES相关", "F:/00 MES", "F:\\00 MES")
    for key in ("MES_JDK", "MES_OJDBC"):
        val = str(cfg.get(key, ""))
        if any(m.replace("\\", "/") in val.replace("\\", "/") for m in dev_markers):
            report(key + " 开发机路径", False,
                   "仍是开发机 F: 路径 (%s) → WinError 2！用 python tools/fix_ora.py 自动修复" % val[:60])
        else:
            report(key + " 开发机路径", True, "非开发机路径")

    # 5. JDK8 + ojdbc6（必须真实存在且是文件）
    jdk = cfg.get("MES_JDK", "")
    ojdbc = cfg.get("MES_OJDBC", "")
    jdk_ok = bool(jdk) and os.path.isfile(jdk)
    report("JDK8 java.exe", jdk_ok, jdk or "未配置 MES_JDK")
    # 【坑2】版本检查：ojdbc6 只兼容 JDK8，JDK11/21 会 ClassNotFound
    if jdk_ok:
        low = jdk.lower()
        is8 = ("jdk1.8" in low or "jre1.8" in low or "/jdk8" in low or "\\jdk8" in low
               or "jdk-8" in low or "java-8" in low)
        if is8:
            report("JDK 版本=8", True, "识别为 JDK8")
        else:
            report("JDK 版本=8", False,
                   "路径不含 jdk1.8/jdk8，可能是 JDK11/21 → ojdbc6 会 ClassNotFoundException。改用 JDK8")
    report("ojdbc6.jar", bool(ojdbc) and os.path.isfile(ojdbc), ojdbc or "未配置 MES_OJDBC")

    # 6. OraQuery.class（取数桥接，随项目拷贝）
    cls = os.path.join(BASE, "tools", "classes", "OraQuery.class")
    report("OraQuery.class", os.path.isfile(cls), cls)

    # 7. plan.db 与关键表
    db = os.path.join(BASE, "data", "plan.db")
    if os.path.isfile(db):
        try:
            con = sqlite3.connect(db)
            n = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            d = con.execute("SELECT count(*) FROM demand").fetchone()[0]
            con.close()
            report("data/plan.db", n >= 10, "%d 张表 / %d 行需求 / %.1f MB" %
                   (n, d, os.path.getsize(db) / 1048576))
        except Exception as ex:
            report("data/plan.db", False, "读取失败: %s" % ex)
    else:
        report("data/plan.db", False, "缺失：从开发机拷贝 data/plan.db 过来")

    # 8. 端口占用
    port = int(cfg.get("API_PORT") or 9100)
    s = socket.socket()
    s.settimeout(1)
    busy = s.connect_ex(("127.0.0.1", port)) == 0
    s.close()
    report("端口 %d" % port, True, "已被占用（服务在运行）" if busy else "空闲（可启动）")

    # 9. health + 【坑3】版本一致性（文件 vs 运行服务）
    health_ver = None
    if busy:
        try:
            with _OPENER.open("http://127.0.0.1:%d/api/health" % port, timeout=3) as r:
                body = r.read().decode("utf-8", "replace")
            h = json.loads(body[:2000])
            report("health 接口", r.status == 200 and h.get("ok") is True, body[:120])
            health_ver = h.get("version")
        except Exception as ex:
            report("health 接口", False, "调用失败: %s" % ex)
    if health_ver:
        try:
            with open(os.path.join(BASE, "app", "version.py"), encoding="utf-8") as f:
                src = f.read()
            import re
            m = re.search(r'VERSION\s*=\s*["\']([^"\']+)', src)
            file_ver = m.group(1) if m else "?"
            if file_ver == health_ver:
                report("版本一致性", True, "文件/服务均 %s" % file_ver)
            else:
                report("版本一致性", False,
                       "文件=%s 服务=%s → 旧进程未重启！停服务再启动" % (file_ver, health_ver))
        except Exception as ex:
            report("版本一致性", False, "读取 version.py 失败: %s" % ex)

    # 10. 实测 Oracle 取数（定位 WinError 2 / 连不上 MES）
    if jdk_ok and ojdbc and os.path.isfile(ojdbc):
        try:
            from app import config as aps_config
            aps_config.apply_server()
            from app import ora
            cols, rows = ora.query("SELECT 1 AS OK FROM DUAL", timeout=20)
            report("Oracle 取数实测", bool(rows), "%s / %s" % (cols, rows[:1]))
        except FileNotFoundError as ex:
            report("Oracle 取数实测", False,
                   "WinError 2 找不到文件: %s（java.exe 路径或 tools 目录不对）" % ex)
        except subprocess.CalledProcessError as ex:
            msg = (ex.stderr or "")[:300]
            report("Oracle 取数实测", False, "java 报错: %s" % msg)
        except Exception as ex:
            report("Oracle 取数实测", False, "%s: %s" % (type(ex).__name__, str(ex)[:300]))
    else:
        report("Oracle 取数实测", False, "JDK/OJDBC 路径未配好，跳过")

    print("=" * 68)
    print("结果：%d PASS / %d FAIL / %d WARN" % (ok_count, fail_count, warn_count))
    if fail_count:
        print("存在 FAIL，请按上面提示逐项处理。")
        print("提示：改 server.json 后，须在页面点【保存服务器配置】或重启服务才生效。")
        sys.exit(1)
    print("环境就绪。双击 启动服务.bat 即可启动。")
    sys.exit(0)


if __name__ == "__main__":
    main()
