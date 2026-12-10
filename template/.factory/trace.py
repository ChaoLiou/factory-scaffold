#!/usr/bin/env python3
"""把一輪工人的動作紀錄轉成 OpenTelemetry 的 span。**整檔共用，腳手架維護。雜湊守它。**

為什麼共用：skill 讀的格式定死（腳手架 docs/factory.md 2.5）。轉換寫在每座工廠自己的
run-worker.sh 裡，格式就會分岔 —— 每座各寫一份，2.5 的「定死」等於沒定（腳手架 #39）。

誰叫它：run-worker.sh，在工人結束之後，包在外面寫。不靠工人自己記得寫。
它讀的是 run-worker.sh 已經存下的 .factory/runs/<run>.jsonl，所以那一份留著當原料。

那一份的格式就是這支程式跟 run-worker.sh 之間的約定。一行一個 JSON 事件：

    {"type": "init",        "t": <秒>, "model": ..., "session_id": ...}
    {"type": "tool_use",    "t": <秒>, "id": ..., "name": ..., "input": {...}}
    {"type": "tool_result", "t": <秒>, "id": ..., "is_error": bool, "denied": bool, "size": <字元數>}
    {"type": "turn",        "t": <秒>, "start": <秒，可以沒有>, "usage": {...}}
    {"type": "result",      "t": <秒>, "subtype": ..., "num_turns": ..., "duration_ms": ...,
                            "usage": {...}, "total_cost_usd": ..., "result": <工人最後的文字>}

範本的 .factory/worker/stream-view.py 寫的就是這個格式。看不懂的行略過，不停。

`turn` 是一次模型呼叫，usage 只有數字，在那次呼叫結束時寫（排在它的 tool_use 之後）。
有 `start` 的 turn 從 message_start 到 message_delta 量的（`--include-partial-messages`），
模型的子 span 直接用那兩個時間，輸出 token 也是那次呼叫最後的（腳手架 #91）。
`size` 是工具回傳內容的字元數，不帶內容。這兩個是後來加的（腳手架 #87），舊的原料沒有，
沒有就不寫那一格。

產出：OTLP JSON（ExportTraceServiceRequest），一輪一個檔案，放在 factory.json 的 trace.path。

| | 怎麼定 |
|---|---|
| trace | **一筆任務一個 trace。** trace id 由 repo 名與任務編號算出來，同一筆任務的每一站落在同一個 trace |
| 一站的 span | 這一輪。名字是 skill，帶任務編號、開始與結束的 commit、模型、輪數、token、結果、被擋幾次 |
| 子 span | 每一個工具呼叫一個。只帶工具名與目標（指令、檔案路徑、模式）與回傳多大，不帶寫進去的內容 |
| 模型的子 span | 每一次模型呼叫一個（原料有 `turn` 才有）。帶那一次的 token，看得出脈絡是在哪一步變大的 |
| 語意慣例 | OpenInference：openinference.span.kind 是 AGENT、LLM 或 TOOL，llm.* 與 tool.name |

推理文字不在原料裡，所以也不會在 span 裡。工人最後的回報也不放 —— 它是工人的自述。

trace.backend 不是 files 的時候什麼都不寫，印一行說明。外部後端的接法還沒定，見 docs/factory.md 9.2。

用法：
  trace.py <run.jsonl> --root <主 repo> --skill <skill> --task <編號>
           --exit <結束碼> [--commit-start <sha>] [--commit-end <sha>]

結束碼一律是 0，除非參數錯了。動作紀錄寫不成不該讓一輪工作變成失敗。
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

MAX = 500

# 工人撞到用量上限的樣子。**跟 dispatch.py 的 LIMIT_RE 是同一條，改一邊要改另一邊。**
# 派工把它記成 limit 並重派；這裡記成 error 的話，監控站只讀 span，會把它算成失敗（腳手架 #60）。
# 只在 is_error 的那一輪比對。派工那邊對應的是結束碼不是 0（腳手架 #198）。
LIMIT_RE = re.compile(r"hit your .{0,40}limit|usage limit|rate limit", re.I)


def short(v):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= MAX else s[: MAX - 1] + "…"


def target(name, inp):
    """工具呼叫的目標。不帶內容：Write 的 content、Edit 的 old/new 都不收。"""
    inp = inp if isinstance(inp, dict) else {}
    for key in ("command", "file_path", "pattern", "skill", "url", "path"):
        if inp.get(key):
            return short(inp[key])
    return short(sorted(inp.keys()))


def attr(key, value):
    if isinstance(value, bool):
        v = {"boolValue": value}
    elif isinstance(value, int):
        v = {"intValue": str(value)}
    elif isinstance(value, float):
        v = {"doubleValue": value}
    else:
        v = {"stringValue": str(value)}
    return {"key": key, "value": v}


def nanos(t):
    return str(int(t * 1_000_000_000))


def load(path):
    events = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and isinstance(ev.get("t"), (int, float)):
                    events.append(ev)
    except FileNotFoundError:
        pass
    return events


def trace_config(root):
    try:
        d = json.load(open(root / ".factory" / "factory.json", encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    t = d.get("trace") or {}
    return t.get("backend", "files"), t.get("path", ".factory/traces")


def token_attrs(usage):
    """usage 換成 llm.token_count.*。根 span 與模型的子 span 用同一套算法。"""
    prompt = int(usage.get("input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    return [
        attr("llm.token_count.prompt", prompt + cache_read + cache_write),
        attr("llm.token_count.prompt_details.cache_read", cache_read),
        attr("llm.token_count.prompt_details.cache_write", cache_write),
        attr("llm.token_count.completion", completion),
        attr("llm.token_count.total", prompt + cache_read + cache_write + completion),
    ]


def llm_spans(events, trace_id, root_id, start):
    """每一行 turn 一個模型的子 span。

    開始：上一筆工具結果回來的時候（第一次呼叫是這一輪的開始）。模型從那時候起在想。
    結束：這次呼叫的第一個 tool_use；沒叫工具就是 turn 寫出的時候。
    turn 是那次呼叫結束時才寫的，所以排在它的 tool_use 之後 —— 時間要往回找。"""
    spans = []
    cursor = start
    first_use = None
    n = 0
    for e in events:
        kind = e.get("type")
        if kind == "tool_use" and first_use is None:
            first_use = e["t"]
        elif kind == "tool_result":
            cursor = max(cursor, e["t"])
        elif kind == "turn":
            usage = e.get("usage")
            if not isinstance(usage, dict):
                first_use = None
                continue
            n += 1
            end = first_use if first_use is not None and first_use >= cursor else e["t"]
            if isinstance(e.get("start"), (int, float)):
                # 呼叫開始與結束都量到了。並行的工具結果可能在 message_delta 之前回來，
                # 那時 cursor 已經往後推，不能拿它當開始。
                cursor, end = e["start"], e["t"]
            spans.append({
                "traceId": trace_id,
                "spanId": secrets.token_hex(8),
                "parentSpanId": root_id,
                "name": "llm",
                "kind": 1,
                "startTimeUnixNano": nanos(cursor),
                "endTimeUnixNano": nanos(max(end, cursor)),
                "attributes": [attr("openinference.span.kind", "LLM"), attr("fac.turn", n)]
                + token_attrs(usage),
                "status": {"code": 1},
            })
            first_use = None
    return spans


def build(events, a, repo, now):
    trace_id = hashlib.sha256(f"{repo}#{a.task}".encode()).hexdigest()[:32]
    root_id = secrets.token_hex(8)

    init = next((e for e in events if e.get("type") == "init"), {})
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    start = events[0]["t"] if events else now
    end = max((e["t"] for e in events), default=now)

    results = {e.get("id"): e for e in events if e.get("type") == "tool_result"}
    children, blocked, errors = [], 0, 0
    uses = [e for e in events if e.get("type") == "tool_use"]
    for i, u in enumerate(uses):
        r = results.get(u.get("id"))
        nxt = uses[i + 1]["t"] if i + 1 < len(uses) else end
        span_end = r["t"] if r else nxt
        denied = bool(r and r.get("denied"))
        failed = bool(r and r.get("is_error"))
        blocked += denied
        errors += failed
        attrs = [
            attr("openinference.span.kind", "TOOL"),
            attr("tool.name", u.get("name") or "?"),
            attr("input.value", target(u.get("name"), u.get("input"))),
            attr("fac.tool.denied", denied),
            attr("fac.tool.answered", r is not None),
        ]
        if r and isinstance(r.get("size"), int) and not isinstance(r.get("size"), bool):
            attrs.append(attr("fac.tool.result_size", r["size"]))
        children.append({
            "traceId": trace_id,
            "spanId": secrets.token_hex(8),
            "parentSpanId": root_id,
            "name": u.get("name") or "?",
            "kind": 1,
            "startTimeUnixNano": nanos(u["t"]),
            "endTimeUnixNano": nanos(max(span_end, u["t"])),
            "attributes": attrs,
            "status": {"code": 2, "message": "denied" if denied else "error"} if failed or denied else {"code": 1},
        })

    children += llm_spans(events, trace_id, root_id, start)

    # 結果：成功、失敗、還是停下來。停下來的判斷不在這裡 —— 那是派工看簽名的事。
    if result is None:
        outcome = "no-result"
    elif result.get("is_error") and LIMIT_RE.search(str(result.get("result") or "")):
        # 只比對失敗的那一輪。成功的報告寫到「rate limit」不算（腳手架 #198）。
        outcome = "limit"
    elif result.get("is_error") or result.get("subtype") != "success":
        outcome = "error"
    else:
        outcome = "success"
    ok = outcome == "success" and a.exit == 0

    usage = (result or {}).get("usage") or {}
    attrs = [
        attr("openinference.span.kind", "AGENT"),
        attr("fac.task", a.task),
        attr("fac.skill", a.skill),
        attr("fac.result", outcome),
        attr("fac.exit_code", a.exit),
        attr("fac.tool_calls", len(uses)),
        attr("fac.tool_errors", errors),
        attr("fac.blocked", blocked),
        attr("fac.run_log", Path(a.run_log).name),
    ]
    if a.commit_start:
        attrs.append(attr("fac.commit.start", a.commit_start))
    # 派工開 worktree 時的起點：ref、短 SHA、落後預設分支幾個 commit（腳手架 #185）。
    # 派工用環境變數交給 run-worker.sh，那一支是工廠自己的，不用改它。
    if os.environ.get("FAC_WORKTREE_START"):
        attrs.append(attr("fac.worktree.start", os.environ["FAC_WORKTREE_START"]))
    if a.commit_end:
        attrs.append(attr("vcs.ref.head.revision", a.commit_end))
    if init.get("model"):
        attrs.append(attr("llm.model_name", init["model"]))
    if init.get("session_id"):
        attrs.append(attr("session.id", init["session_id"]))
    if result is not None:
        attrs += token_attrs(usage) + [
            attr("fac.num_turns", int(result.get("num_turns") or 0)),
        ]
        if isinstance(result.get("total_cost_usd"), (int, float)):
            attrs.append(attr("llm.cost.total", float(result["total_cost_usd"])))

    root_span = {
        "traceId": trace_id,
        "spanId": root_id,
        "name": a.skill,
        "kind": 1,
        "startTimeUnixNano": nanos(start),
        "endTimeUnixNano": nanos(end),
        "attributes": attrs,
        "status": {"code": 1} if ok else {"code": 2, "message": f"{outcome}, exit {a.exit}"},
    }

    return {
        "resourceSpans": [{
            "resource": {"attributes": [
                attr("service.name", "factory"),
                attr("fac.repo", repo),
            ]},
            "scopeSpans": [{
                "scope": {"name": "fac.trace", "version": "1"},
                "spans": [root_span] + children,
            }],
        }]
    }


def main():
    p = argparse.ArgumentParser(description="把一輪工人的動作紀錄轉成 OpenTelemetry 的 span")
    p.add_argument("run_log")
    p.add_argument("--root", required=True, help="主 repo。worktree 跑完會被移除，所以寫在主 repo")
    p.add_argument("--skill", required=True)
    p.add_argument("--task", required=True, type=int)
    p.add_argument("--exit", required=True, type=int)
    p.add_argument("--commit-start", default="")
    p.add_argument("--commit-end", default="")
    a = p.parse_args()

    if not Path(a.run_log).name:
        p.error("run_log 要是一個檔案路徑")
    root = Path(a.root).resolve()
    backend, rel = trace_config(root)
    if backend != "files":
        print(f"動作紀錄：trace.backend 是 {backend}，外部後端的接法還沒定，這一輪沒寫 span", file=sys.stderr)
        return 0

    out_dir = root / rel
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        doc = build(load(a.run_log), a, root.name, time.time())
        name = Path(a.run_log).name
        name = name[: -len(".jsonl")] if name.endswith(".jsonl") else name
        out = out_dir / f"{name}.json"
        tmp = out.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, out)
    except Exception as e:  # 動作紀錄寫不成，不該讓一輪工作變成失敗
        print(f"動作紀錄：span 沒寫成：{e}", file=sys.stderr)
        return 0
    print(f"動作紀錄：{out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
