#!/usr/bin/env python3
"""把 claude -p 的 stream-json 翻成人看得懂的一行一句，並把動作存成檔案。

**這一份是這座工廠自己的，腳手架不碰它。** 範本只是起始值。

用法：claude -p ... --output-format stream-json --verbose --include-partial-messages | stream-view.py <紀錄檔>

--include-partial-messages 不給也跑得動，但每一步的輸出 token 會偏低：
assistant 事件帶的 usage 是那次呼叫開始時的。給了，串流多送 message_delta，
裡面是那次呼叫最後的 usage，turn 就照它記（腳手架 #91）。

畫面上：每一個工具呼叫一行，被擋的標出來，最後印結果。
紀錄檔：每一行一個事件，JSON。**推理文字丟掉，動作留著**（CLAUDE.md「動作紀錄」）。
紀錄檔的格式是跟 .factory/trace.py 的約定，見那支的說明。run-worker.sh 在工人結束之後叫它轉成 span。

結束碼：工人的結果是錯誤就非零，讓派工看得到。

最後每一個被擋的動作印一行「fac-blocked: <動作>」。那是跟派工的約定
（腳手架 docs/factory.md 5.5.5.6）：工人說沒有繞路不算數，派工看這幾行。
"""

import json
import sys
import time

MAX = 160


def short(v):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= MAX else s[: MAX - 1] + "…"


def describe(name, inp):
    if name == "Bash":
        return f"跑  {short(inp.get('command', ''))}"
    if name in ("Read", "Write", "Edit"):
        verb = {"Read": "讀", "Write": "寫", "Edit": "改"}[name]
        return f"{verb}  {inp.get('file_path', '')}"
    if name in ("Glob", "Grep"):
        return f"找  {name} {short(inp.get('pattern', ''))}"
    if name == "Skill":
        return f"載入 skill  {inp.get('skill', '')}"
    return f"{name}  {short(inp)}"


def say(line):
    print(f"{time.strftime('%H:%M:%S')}  {line}", flush=True)


def main():
    out = open(sys.argv[1], "a", encoding="utf-8") if len(sys.argv) > 1 and sys.argv[1] else None
    names = {}
    calls = {}
    blocked = []
    failed = False

    def keep(event):
        if out:
            out.write(json.dumps(event, ensure_ascii=False) + "\n")
            out.flush()

    # 一次模型呼叫一行 turn。同一個 message.id 的事件只留最後一個 usage，
    # 換 id、出現 user 或 result、串流結束時才寫出。
    # 並行的工具呼叫會被 user 事件切開（工具 A、結果 A、工具 B），同一個 id 回來時不再寫（#139）。
    pending = {"id": None, "usage": None}
    written = set()
    # 有 stream_event 就是 --include-partial-messages。那時 turn 只從 message_delta 寫，
    # assistant 事件的 usage 不用：它的輸出 token 是呼叫開始時的（#91）。
    partial = {"on": False, "id": None, "start": None}

    def flush_turn():
        if pending["usage"]:
            keep({"type": "turn", "t": time.time(), "usage": pending["usage"]})
            if pending["id"] is not None:
                written.add(pending["id"])
        pending["id"] = None
        pending["usage"] = None

    def numbers(usage):
        if not isinstance(usage, dict):
            return {}
        return {k: v for k, v in usage.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)}

    def size_of(content):
        if isinstance(content, str):
            return len(content)
        if isinstance(content, list):
            total = 0
            for c in content:
                t = c.get("text") if isinstance(c, dict) else None
                total += len(t) if isinstance(t, str) else 0
            return total
        return 0

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            say(raw)
            continue
        kind = ev.get("type")

        if kind in ("user", "result"):
            flush_turn()

        if kind == "stream_event":
            partial["on"] = True
            se = ev.get("event") or {}
            if se.get("type") == "message_start":
                partial["id"] = (se.get("message") or {}).get("id")
                partial["start"] = time.time()
            elif se.get("type") == "message_delta":
                nums = numbers(se.get("usage"))
                if nums:
                    keep({"type": "turn", "t": time.time(), "start": partial["start"], "usage": nums})
                partial["id"] = partial["start"] = None
            # 其他的 partial 事件是一個字一個字的內容。推理文字不留，畫面上也不印。

        elif kind == "system" and ev.get("subtype") == "init":
            say(f"開始  模型 {ev.get('model', '?')}")
            keep({"type": "init", "t": time.time(), "model": ev.get("model"),
                  "session_id": ev.get("session_id"), "tools": ev.get("tools")})

        elif kind == "assistant":
            msg = ev.get("message") or {}
            mid = msg.get("id")
            if mid is None or mid != pending["id"]:
                flush_turn()
            nums = numbers(msg.get("usage")) if (mid is None or mid not in written) and not partial["on"] else {}
            if nums:
                pending["usage"] = nums
                # 沒有 id 就去不了重：每個事件各記一行
                pending["id"] = mid
            elif mid is not None:
                pending["id"] = mid
            for block in msg.get("content") or []:
                if block.get("type") == "tool_use":
                    names[block.get("id")] = block.get("name")
                    calls[block.get("id")] = describe(block.get("name"), block.get("input") or {})
                    say(describe(block.get("name"), block.get("input") or {}))
                    keep({"type": "tool_use", "t": time.time(), "id": block.get("id"),
                          "name": block.get("name"), "input": block.get("input")})
                # 文字是推理。畫面上不印，紀錄也不留。

        elif kind == "user":
            for block in (ev.get("message") or {}).get("content") or []:
                if block.get("type") != "tool_result":
                    continue
                content = block.get("content")
                text = content if isinstance(content, str) else " ".join(
                    c.get("text", "") for c in content or [] if isinstance(c, dict))
                low = text.lower()
                # 被允許清單擋下，或叫了一個這一版沒有的工具。兩種都是撞牆。
                # 只看失敗的結果：成功的結果裡也會有這些字，例如 diff 改到 tools.json。
                denied = bool(block.get("is_error")) and (
                    "permission" in low or "requires approval" in low or "no such tool" in low)
                if denied:
                    blocked.append(calls.get(block.get("tool_use_id"), "?"))
                if block.get("is_error"):
                    say(f"  {'被擋' if denied else '失敗'}：{short(text)}")
                keep({"type": "tool_result", "t": time.time(), "id": block.get("tool_use_id"),
                      "name": names.get(block.get("tool_use_id")),
                      "is_error": bool(block.get("is_error")), "denied": denied,
                      "size": size_of(content)})

        elif kind == "result":
            failed = bool(ev.get("is_error")) or ev.get("subtype") != "success"
            usage = ev.get("usage") or {}
            say(f"結束  {ev.get('subtype')}，{ev.get('num_turns')} 輪，"
                f"{round((ev.get('duration_ms') or 0) / 1000)} 秒，"
                f"輸入 {usage.get('input_tokens', 0)} + 快取 {usage.get('cache_read_input_tokens', 0)}，"
                f"輸出 {usage.get('output_tokens', 0)} token")
            keep({"type": "result", "t": time.time(), "subtype": ev.get("subtype"),
                  "is_error": ev.get("is_error"), "num_turns": ev.get("num_turns"),
                  "duration_ms": ev.get("duration_ms"), "usage": usage,
                  "total_cost_usd": ev.get("total_cost_usd"), "result": ev.get("result")})
            print("\n" + (ev.get("result") or ""), flush=True)

    flush_turn()

    for b in blocked:
        print(f"fac-blocked: {b}", flush=True)

    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
