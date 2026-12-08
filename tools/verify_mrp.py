#!/usr/bin/env python
"""MRP 可复现性验证：对同一需求批次连续运行 N 次，比对业务字段是否逐行一致。

用法：
    python tools/verify_mrp.py                 # 用最新提取批次跑 2 次
    python tools/verify_mrp.py --mid XXX --runs 2
"""
import argparse
import hashlib
import json
import urllib.request

BASE = "http://localhost:9100"
TIMEOUT = 600


def api(path, payload=None, method=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method or ("POST" if data else "GET"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def normalize(rows):
    """去掉每次运行都会变的 run_id 和自增 id，其余业务字段全保留。"""
    return [{k: v for k, v in r.items() if k not in ("run_id", "id")} for r in rows]


def digest(rows):
    canon = json.dumps(sorted(normalize(rows), key=lambda r: json.dumps(r, sort_keys=True, ensure_ascii=False)),
                       sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mid", default="", help="需求批次 MID，留空取最新")
    p.add_argument("--runs", type=int, default=2)
    args = p.parse_args()

    mid = args.mid
    if not mid:
        batches = api("/api/demand/batches")
        if not batches:
            raise SystemExit("没有需求批次，请先提取订单")
        mid = batches[0]["mid"]
    print(f"需求批次 MID = {mid}")

    results = []
    for i in range(args.runs):
        r = api("/api/mrp/run", {"mid": mid})
        details = api(f"/api/mrp/{{}}/details?limit=10000".format(r["run_id"]))
        h = digest(details["rows"] if isinstance(details, dict) else details)
        results.append((r, details, h))
        n = len(details["rows"]) if isinstance(details, dict) else len(details)
        print(f"第 {i+1} 次: run_id={r['run_id']} 需求={r['demands']} 明细={r['details']}(接口{n}) "
              f"异常={r['issues']} sha256={h[:16]}…")

    hashes = {x[2] for x in results}
    print("\n结论:", "完全一致（逐行业务字段相同）" if len(hashes) == 1 else "不一致！")
    if len(hashes) > 1:
        a = normalize(results[0][1]["rows"] if isinstance(results[0][1], dict) else results[0][1])
        b = normalize(results[-1][1]["rows"] if isinstance(results[-1][1], dict) else results[-1][1])
        ka = {json.dumps(r, sort_keys=True, ensure_ascii=False) for r in a}
        kb = {json.dumps(r, sort_keys=True, ensure_ascii=False) for r in b}
        print("仅第1次有:", len(ka - kb), "仅末次有:", len(kb - ka))
        for x in list(ka - kb)[:5]:
            print("  -", x[:300])
        for x in list(kb - ka)[:5]:
            print("  +", x[:300])


if __name__ == "__main__":
    main()
