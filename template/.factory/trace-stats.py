#!/usr/bin/env python3
"""監控站算離群的唯一工具。讀 .factory/traces/ 的 span，只印數字。
**整檔共用，腳手架維護。雜湊守它。**

為什麼是一支腳本（腳手架 #137）：

監控站 3.3 要挑「達到同一站其他輪中位數幾倍」的那一輪。這得跨好幾個 span 檔算中位數，
而監控站的允許清單沒有任何能算數的工具。放行 `python3 .factory/tmp/*` 等於放行任意程式，
所以工人只能在推理裡自己算 —— span 一多就算錯，而且算錯了不留痕跡。

這一支把算數從 skill 層推到架構層：門檻照 factory.json 的 monitor.outliers，
沒有那一格就用預設值，並在輸出寫明。工人只讀結果，不自己算。

它只讀「一站的 span」（openinference.span.kind 是 AGENT 的那一個），不讀工具呼叫的子 span，
所以指令全文不會出現在輸出裡。

它印一份 JSON：

    {
      "since": "...",                       # 這段期間從哪裡開始
      "thresholds": {"failed_runs", "ratio_to_median", "min_runs", "defaults": bool},
      "window": {"runs", "tokens", "cost", "seconds"},   # 這段期間的合計，3.4 token 時間用
      "previous": {"since", "until", "complete", "runs", "tokens", "cost", "seconds"},
                                            # 一樣長的上一段。complete 是 false：動作紀錄沒那麼早，比不得
      "stations": {"<skill>": {             # 這段期間 token 多的在前
          "runs", "runs_in_window", "median_tokens", "median_seconds",
          "tokens_in_window", "token_share",       # 這一站的 token 合計、占全部幾成（0 到 1）
          "token_outlier_runs", "token_outlier_share",  # token 離群的幾輪、占這一站的 token 幾成
          "previous_tokens", "previous_token_share"}},  # 上一段的同兩個數字
      "outlier_runs": <離群的輪數>,          # 一輪只數一次
      "outliers": [{"run", "task", "skill", "ratio", "metrics"}],  # 一輪一筆，ratio 大的在前
                                            # metrics 是 {"tokens"|"seconds": {"value", "median", "ratio"}}，
                                            # 只有離群的那幾項；ratio 是其中最大的
      "report_outliers": [...],             # 同一個形狀。每一站 token 最多的 3 筆，報告只列這些
      "failed":   [{"task", "skill", "runs": [...]}],     # 同一站對同一筆任務失敗 failed_runs 輪以上
      "skipped":  <讀不懂的檔案數>
    }

中位數拿同一站「其他輪」算：全部歷史，扣掉那一輪自己。只有這段期間的輪才會被挑出來。
同一站（扣掉自己）少於 min_runs 輪不比。
失敗是 fac.result 為 error 或 no-result。limit 不算：那是撞到用量上限，派工已經重派。

用法：.factory/trace-stats.py [--since <YYYY-MM-DD、ISO 8601 或 run 編號 YYYYMMDD-HHMMSS>]
不給 --since 就是過去七天。
"""

import json
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = {"failed_runs": 2, "ratio_to_median": 2, "min_runs": 3}
FAILED = {"error", "no-result"}
# 報告每一站列幾輪離群。全部列出來沒有人讀（腳手架 #210）。
REPORT_PER_STATION = 3


def config():
    try:
        d = json.loads((ROOT / ".factory" / "factory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    path = (d.get("trace") or {}).get("path") or ".factory/traces"
    got = ((d.get("monitor") or {}).get("outliers")) or {}
    th, used_default = {}, False
    for k, v in DEFAULTS.items():
        if isinstance(got.get(k), (int, float)) and not isinstance(got.get(k), bool):
            th[k] = got[k]
        else:
            th[k], used_default = v, True
    th["defaults"] = used_default
    return ROOT / path, th


def parse_since(s):
    if s is None:
        return datetime.now(timezone.utc) - timedelta(days=7)
    for fmt in ("%Y%m%d-%H%M%S", "%Y-%m-%d"):
        try:
            # run 編號是派工那台機器的本地時間，跟檔名一樣
            t = datetime.strptime(s, fmt)
            return t.astimezone(timezone.utc) if fmt == "%Y%m%d-%H%M%S" else t.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        sys.exit(f"trace-stats: 看不懂 --since {s!r}。給 YYYY-MM-DD、ISO 8601 或 YYYYMMDD-HHMMSS")
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def value(v):
    for k in ("intValue", "doubleValue", "stringValue", "boolValue"):
        if k in v:
            x = v[k]
            if k == "intValue":
                return int(x)
            return x
    return None


def agent_span(doc):
    for rs in doc.get("resourceSpans", []):
        for ss in rs.get("scopeSpans", []):
            for sp in ss.get("spans", []):
                attrs = {a["key"]: value(a.get("value", {})) for a in sp.get("attributes", [])}
                if attrs.get("openinference.span.kind") == "AGENT":
                    return sp, attrs
    return None, None


def load(trace_dir):
    runs, skipped = [], 0
    for f in sorted(trace_dir.glob("*.json")):
        try:
            sp, a = agent_span(json.loads(f.read_text(encoding="utf-8")))
            start, end = int(sp["startTimeUnixNano"]), int(sp["endTimeUnixNano"])
        except (OSError, ValueError, TypeError, KeyError):
            skipped += 1
            continue
        runs.append({
            "run": f.stem,
            "task": a.get("fac.task"),
            "skill": a.get("fac.skill") or sp.get("name"),
            "result": a.get("fac.result"),
            "start": start,
            "tokens": a.get("llm.token_count.total"),
            "seconds": round((end - start) / 1e9, 1) if end >= start else None,
            "cost": a.get("llm.cost.total"),
        })
    return runs, skipped


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def total(rs, k):
    return round(sum(num(r[k]) for r in rs), 4)


def share(part, whole):
    return round(part / whole, 3) if whole else None


def main(argv):
    since_arg = None
    if argv[:1] == ["--since"] and len(argv) == 2:
        since_arg = argv[1]
    elif argv:
        sys.exit("用法：.factory/trace-stats.py [--since <YYYY-MM-DD、ISO 8601 或 YYYYMMDD-HHMMSS>]")
    since = parse_since(since_arg)
    now = datetime.now(timezone.utc)
    since_ns = int(since.timestamp() * 1e9)
    prev_since = since - max(now - since, timedelta(0))
    prev_ns = int(prev_since.timestamp() * 1e9)
    trace_dir, th = config()
    runs, skipped = load(trace_dir) if trace_dir.is_dir() else ([], 0)

    by_skill = {}
    for r in runs:
        by_skill.setdefault(r["skill"], []).append(r)
    window = [r for r in runs if r["start"] >= since_ns]
    previous = [r for r in runs if prev_ns <= r["start"] < since_ns]

    def med(xs):
        xs = [x for x in xs if isinstance(x, (int, float))]
        return statistics.median(xs) if xs else None

    outliers = []
    for r in window:
        others = [o for o in by_skill[r["skill"]] if o is not r]
        if len(others) < th["min_runs"]:
            continue
        metrics = {}
        for metric in ("tokens", "seconds"):
            v, m = r[metric], med(o[metric] for o in others)
            if not isinstance(v, (int, float)) or not m:
                continue
            if v >= th["ratio_to_median"] * m:
                metrics[metric] = {"value": v, "median": m, "ratio": round(v / m, 2)}
        if metrics:
            # 一輪一筆。token 與時間各算一筆的話，同一輪會被數兩次（腳手架 #210）。
            outliers.append({"run": r["run"], "task": r["task"], "skill": r["skill"],
                             "ratio": max(x["ratio"] for x in metrics.values()), "metrics": metrics})

    outliers.sort(key=lambda o: -o["ratio"])

    tokens_of = {r["run"]: num(r["tokens"]) for r in window}
    all_tokens, all_previous = total(window, "tokens"), total(previous, "tokens")
    stations, report_outliers = {}, []
    for s, rs in by_skill.items():
        mine = total((r for r in window if r["skill"] == s), "tokens")
        before = total((r for r in previous if r["skill"] == s), "tokens")
        heavy = [o["run"] for o in outliers if o["skill"] == s and "tokens" in o["metrics"]]
        stations[s] = {
            "runs": len(rs),
            "runs_in_window": sum(1 for r in rs if r["start"] >= since_ns),
            "median_tokens": med(r["tokens"] for r in rs),
            "median_seconds": med(r["seconds"] for r in rs),
            "tokens_in_window": mine,
            "token_share": share(mine, all_tokens),
            "token_outlier_runs": len(heavy),
            "token_outlier_share": share(sum(tokens_of[h] for h in heavy), mine),
            "previous_tokens": before,
            "previous_token_share": share(before, all_previous),
        }
    stations = dict(sorted(stations.items(), key=lambda kv: (-kv[1]["tokens_in_window"], str(kv[0]))))
    for s in stations:
        report_outliers += sorted((o for o in outliers if o["skill"] == s),
                                  key=lambda o: -tokens_of[o["run"]])[:REPORT_PER_STATION]

    fails = {}
    for r in window:
        if r["result"] in FAILED:
            fails.setdefault((r["task"], r["skill"]), []).append(r["run"])
    failed = [{"task": t, "skill": s, "runs": rs}
              for (t, s), rs in sorted(fails.items(), key=lambda kv: str(kv[0])) if len(rs) >= th["failed_runs"]]

    sums = lambda rs: {"runs": len(rs), **{k: total(rs, k) for k in ("tokens", "cost", "seconds")}}
    out = {
        "since": since.isoformat(),
        "thresholds": th,
        "window": sums(window),
        "previous": {"since": prev_since.isoformat(), "until": since.isoformat(),
                     "complete": bool(runs) and min(r["start"] for r in runs) <= prev_ns, **sums(previous)},
        "stations": stations,
        "outlier_runs": len(outliers),
        "outliers": outliers,
        "report_outliers": report_outliers,
        "failed": failed,
        "skipped": skipped,
    }
    if not trace_dir.is_dir():
        out["note"] = f"沒有動作紀錄：{trace_dir.relative_to(ROOT) if trace_dir.is_relative_to(ROOT) else trace_dir} 不存在"
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main(sys.argv[1:])
