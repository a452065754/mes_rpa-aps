"""扫描旧版 PlanWebSite 的 SQL，提取数据来源表（只读，不修改远端文件）。"""
import os
import re
import sys
from collections import Counter, defaultdict

ROOT = sys.argv[1] if len(sys.argv) > 1 else r"//192.168.0.28/d$/bgserver/PlanWebSite"
PAT = re.compile(
    r"\b(?:from|join|insert\s+into|update|delete\s+from)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
IGNORE = {"select", "the", "a", "dual", "table", "dual", "temp", "values", "set", "where", "group", "order"}

per_file = defaultdict(Counter)
all_tables = Counter()
for dirpath, _, files in os.walk(ROOT):
    for fn in files:
        if not fn.lower().endswith((".ashx", ".aspx", ".cs")):
            continue
        path = os.path.join(dirpath, fn)
        try:
            text = open(path, encoding="utf-8-sig", errors="replace").read()
        except OSError:
            continue
        rel = os.path.relpath(path, ROOT)
        if "webajax" not in rel.replace("\\", "/") and "App_Code" not in rel.replace("\\", "/"):
            continue
        for name in PAT.findall(text):
            t = name.upper()
            if t in IGNORE or len(t) < 3:
                continue
            per_file[rel][t] += 1
            all_tables[t] += 1

print("=== 全局高频表 ===")
for t, c in all_tables.most_common(80):
    print(f"{c:5d}  {t}")

print("\n=== MRP 相关接口的表来源 ===")
for f in sorted(per_file):
    if "/mrp/" in f.replace("\\", "/") or "mrp" in f.lower():
        tables = ", ".join(sorted(per_file[f]))
        print(f"{f}: {tables}")
