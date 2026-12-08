"""修复 WinError 2：自动探测本机 JDK(java.exe) + ojdbc6.jar，写入 config/server.json，并实测 Oracle 取数。

用法（在项目根目录，即含 run.py 的目录）：
    python tools/fix_ora.py

脚本只改 server.json 的 MES_JDK / MES_OJDBC 两项，其余配置（含 MES 主机、账号、端口）原样保留。
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_FILE = os.path.join(BASE, "config", "server.json")
TOOLS_DIR = os.path.join(BASE, "tools")
CLASSES_DIR = os.path.join(TOOLS_DIR, "classes")
DRIVES = ["C:", "D:", "E:", "F:"]


def log(tag, msg):
    print("[%s] %s" % (tag, msg), flush=True)


def read_server():
    try:
        with open(SERVER_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_server(cfg):
    os.makedirs(os.path.dirname(SERVER_FILE), exist_ok=True)
    tmp = SERVER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SERVER_FILE)


def _walk_limited(roots, needle, maxdepth=6, skip=("Windows", "ProgramData", "$Recycle.Bin", "AppData")):
    """在常见根目录下按深度限制搜索文件名匹配 needle 的文件，避免全盘遍历过慢。"""
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirs, files in os.walk(root):
            depth = dirpath[len(root):].count(os.sep)
            dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
            if depth >= maxdepth:
                dirs[:] = []
            for f in files:
                if f.lower() == needle.lower():
                    return os.path.join(dirpath, f)
    return None


def find_java(current):
    """返回 (路径, 来源)。现有配置 → JDK8 常见位置 → JAVA_HOME → PATH → 其它 → 深度搜索。
    ojdbc6 只能配 JDK8，所以 JDK8 优先于 JAVA_HOME（后者可能指向 JDK11/21）。"""
    if current and os.path.isfile(current):
        return current, "现有配置（可用）"
    pats = []
    for d in DRIVES:
        pats += [
            d + "/Program Files/Java/jdk1.8*/bin/java.exe",
            d + "/Program Files/Java/jre1.8*/bin/java.exe",
            d + "/Program Files (x86)/Java/jdk1.8*/bin/java.exe",
            d + "/jdk1.8*/bin/java.exe",
            d + "/Java/jdk1.8*/bin/java.exe",
            d + "/APS/*jdk1.8*/bin/java.exe",
            d + "/*MES*/**/jdk1.8*/bin/java.exe",
            d + "/*Mestar*/**/jdk1.8*/bin/java.exe",
        ]
    for pat in pats:
        hits = [p for p in glob.glob(pat, recursive=True) if os.path.isfile(p)]
        if hits:
            return hits[0].replace("\\", "/"), "自动搜索(JDK8): " + pat
    jh = os.environ.get("JAVA_HOME", "")
    if jh:
        p = os.path.join(jh, "bin", "java.exe")
        if os.path.isfile(p):
            return p, "JAVA_HOME"
    which = shutil.which("java")
    if which and os.path.isfile(which):
        return which, "PATH"
    # 其它 JDK 版本（glob）
    pats = []
    for d in DRIVES:
        pats += [
            d + "/Program Files/Java/jdk*/bin/java.exe",
            d + "/Program Files/Java/jre*/bin/java.exe",
            d + "/Program Files (x86)/Java/jdk*/bin/java.exe",
            d + "/jdk*/bin/java.exe",
            d + "/Java/jdk*/bin/java.exe",
            d + "/APS/*jdk*/bin/java.exe",
        ]
    pats += [os.path.join(BASE, "**", "java.exe")]
    for pat in pats:
        hits = [p for p in glob.glob(pat, recursive=True) if os.path.isfile(p)]
        if hits:
            return hits[0].replace("\\", "/"), "自动搜索: " + pat
    # 深度限制遍历（覆盖 D:/xxx/jdk1.8/bin/java 这类非标准位置）
    roots = [d + "/" for d in DRIVES if os.path.isdir(d + "/")]
    hit = _walk_limited(roots, "java.exe", maxdepth=7)
    if hit:
        return hit.replace("\\", "/"), "深度搜索"
    return None, None


def find_ojdbc(current):
    if current and os.path.isfile(current):
        return current, "现有配置（可用）"
    # 项目内优先
    pats = [os.path.join(BASE, "**", "ojdbc*.jar")]
    for d in DRIVES:
        pats += [
            d + "/**/ojdbc6*.jar",
            d + "/**/ojdbc8*.jar",
        ]
    for pat in pats:
        hits = [p for p in glob.glob(pat, recursive=True) if os.path.isfile(p)]
        if hits:
            return hits[0].replace("\\", "/"), "自动搜索"
    for needle in ("ojdbc6-11.2.0.3.jar", "ojdbc6.jar", "ojdbc8.jar"):
        roots = [d + "/" for d in DRIVES if os.path.isdir(d + "/")]
        hit = _walk_limited(roots, needle, maxdepth=8)
        if hit:
            return hit.replace("\\", "/"), "深度搜索"
    return None, None


def test_query(java, ojdbc):
    """用找到的 java + ojdbc 实测 SELECT 1 FROM DUAL，返回 (ok, 输出)。"""
    cfg = read_server()
    env = os.environ.copy()
    env.update({
        "MES_ORACLE_HOST": str(cfg.get("MES_HOST", "192.168.0.26")),
        "MES_ORACLE_PORT": str(cfg.get("MES_PORT", "1521")),
        "MES_ORACLE_SERVICE": str(cfg.get("MES_SERVICE", "ORCL")),
        "MES_ORACLE_USER": str(cfg.get("MES_USER", "")),
        "MES_ORACLE_PASS": str(cfg.get("MES_PASS", "")),
    })
    cmd = [
        java, "-Dfile.encoding=UTF-8",
        "-cp", ojdbc + ";" + CLASSES_DIR,
        "OraQuery", "SELECT 1 AS OK FROM DUAL",
    ]
    try:
        out = subprocess.check_output(
            cmd, cwd=TOOLS_DIR, text=True, env=env,
            encoding="utf-8", errors="replace", timeout=60,
        )
        return True, out.strip()[:500]
    except FileNotFoundError as e:
        return False, "WinError 2 / FileNotFoundError: %s" % e
    except subprocess.CalledProcessError as e:
        return False, "java 执行失败(returncode=%s): %s" % (e.returncode, (e.stderr or "")[:500])
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def reload_service(password="admin123"):
    """通知正在运行的服务重新加载 server.json（走后台 API，等价于页面点【保存服务器配置】）。
    返回 (ok, 说明)。服务没启动或密码不对时返回 False，由调用方提示用户手动处理。"""
    port = 9100
    try:
        with open(SERVER_FILE, encoding="utf-8") as f:
            port = int(json.load(f).get("API_PORT", 9100))
    except Exception:
        pass
    base = "http://127.0.0.1:%d" % port

    # 关键：绕过系统代理（公司 HTTP_PROXY 会把 127.0.0.1 请求吞掉返回 502）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def post(path, payload, token=None):
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Admin-Token"] = token
        req = urllib.request.Request(base + path, data=data, headers=headers, method="POST")
        with opener.open(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        login = post("/api/admin/login", {"password": password})
        token = login["token"]
        # 空 values：save_server 不会改文件，但会触发 apply_server() + ora.clear_cache()
        post("/api/admin/server", {"values": {}}, token=token)
        return True, "服务配置已热重载（等价页面点【保存服务器配置】）"
    except Exception as e:
        return False, "自动重载失败(%s: %s)" % (type(e).__name__, e)


def main():
    log("开始", "自动探测 JDK / ojdbc（项目目录: %s）" % BASE)
    cfg = read_server()
    java, java_src = find_java(cfg.get("MES_JDK"))
    ojdbc, oj_src = find_ojdbc(cfg.get("MES_OJDBC"))

    log("JDK", ("%s  [%s]" % (java, java_src)) if java else "未找到 java.exe")
    log("ojdbc", ("%s  [%s]" % (ojdbc, oj_src)) if ojdbc else "未找到 ojdbc*.jar")

    if not java or not ojdbc:
        log("失败", "缺少 JDK8 或 ojdbc6.jar。请把它们拷到服务器（见下方提示）后重跑本脚本。")
        if not java:
            log("提示", "JDK8：把开发机 F:/00 MES相关/AI使用/Mestar_Home-7415-final/jdk1.8.0_181 整个目录拷到服务器，例如 D:/JDK8/")
        if not ojdbc:
            log("提示", "ojdbc6.jar：把开发机 F:/00 MES相关/AI使用/Mestar_Home-7415-final/config/lib/ojdbc6-11.2.0.3.jar 拷到服务器，例如 D:/APS/ojdbc6.jar")
        return 2

    ok, out = test_query(java, ojdbc)
    if not ok:
        log("失败", "Oracle 取数实测未通过: " + out)
        log("提示", "若报 ClassNotFoundException → ojdbc 版本不对或路径含中文/空格；若报连接超时 → 检查 MES_HOST 与网络")
        return 3

    # 实测通过才写回配置
    cfg["MES_JDK"] = java.replace("\\", "/")
    cfg["MES_OJDBC"] = ojdbc.replace("\\", "/")
    write_server(cfg)
    log("成功", "Oracle 取数实测通过: " + out)
    log("写入", "MES_JDK   = " + cfg["MES_JDK"])
    log("写入", "MES_OJDBC = " + cfg["MES_OJDBC"])

    # 关键：直接写文件不会更新运行中服务的内存配置，必须通知服务重载
    pwd = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("APS_ADMIN_PASSWORD", "admin123")
    ok2, note = reload_service(pwd)
    if ok2:
        log("重载", note)
        log("下一步", "回页面重新点【提取订单】即可，无需重启服务。")
    else:
        log("警告", note)
        log("下一步", "请在页面【服务器配置】点一次【保存服务器配置】（或重启服务），再点【提取订单】。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
