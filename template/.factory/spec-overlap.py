#!/usr/bin/env python3
"""這一份規格要改的檔案，跟其他還沒做完的規格有沒有重疊（腳手架 #223）。

**整檔共用，腳手架維護。雜湊守它。** push-spec.sh 推 design 與 tasks 之前叫它，規格站不用自己跑。

為什麼：兩份規格並行寫，各自在同一個型別加同一個欄位、名字不同。各自的 CI 都綠，
到 merge queue 才紅，那時實作、審查、驗證都跑完了。兩個欄位都是選填的話連紅都不會紅。
檔案清單兩邊都寫了，只是沒有人去比。比對算得出來，所以不靠工人記得。

比的對象：
  - 還沒合併的 origin/spec/<n>。兩份常常同時在寫，只看預設分支看不到
  - 預設分支上 phase 是 implementing 的。規格合併了，子任務還沒全部關掉

有重疊，而這一份還沒有寫怎麼處理，就把對方那幾列印出來，exit 1，push-spec.sh 不推。
寫在 design.md 或 tasks.md 的「## 跟別的規格重疊」那一節，提到對方的 #編號 就算寫了。
它只看有沒有寫，不看寫得對不對。

兩份同時推到這一步還是可能互相漏看。它只能減少，不能取代 merge queue 紅了之後的退回。

用法：.factory/spec-overlap.py <feature>   在規格站的 worktree 裡跑。不 fetch，呼叫端先 fetch 過。
"""

import json
import re
import subprocess
import sys
from pathlib import Path

HEADING = "跟別的規格重疊"
# 檔案清單的一列：第一格開頭是反引號包著的路徑，要有斜線。只寫檔名的認不出是哪一個。一格可以有好幾個。
FILE_ROW = re.compile(r"^\s*\|\s*(`[^|]*)\|")
FILE_PATH = re.compile(r"`([^`\s]+/[^`\s]+\.[A-Za-z0-9]+)`")
LINES_MAX = 3


def git(*args):
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def default_branch():
    out = (git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD") or "").strip()
    return out or "origin/main"


def files_of(design):
    """design.md 檔案清單的那幾列：路徑 → 那一列的原文。"""
    out = {}
    for line in (design or "").splitlines():
        m = FILE_ROW.match(line)
        for path in FILE_PATH.findall(m.group(1)) if m else ():
            out.setdefault(path, []).append(line.strip())
    return out


def answered(number, *texts):
    """「## 跟別的規格重疊」那一節有沒有提到 #number。"""
    for text in texts:
        inside = False
        for line in (text or "").splitlines():
            if re.match(r"^#{1,6}\s", line):
                inside = HEADING in line
            elif inside and re.search(rf"#{number}(?!\d)", line):
                return True
    return False


def specs_at(ref):
    """ref 上每一份規格：(feature, spec.json)。"""
    for path in (git("ls-tree", "-r", "-z", "--name-only", ref, "--", "specs/") or "").split("\0"):
        parts = path.split("/")
        if len(parts) != 3 or parts[2] != "spec.json":
            continue
        try:
            d = json.loads(git("show", f"{ref}:{path}") or "")
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("issue"), int):
            yield parts[1], d


def past(d):
    """tasks 寫出來了，或已經開工：它不會再比對一次，所以不會回頭看這一份。"""
    return d.get("phase") == "implementing" or \
        bool(((d.get("approvals") or {}).get("tasks") or {}).get("generated"))


def others(mine, base):
    """其他還沒做完的規格：編號 → (ref, feature, past)。分支上那一版蓋過預設分支那一版。"""
    found = {}
    for feature, d in specs_at(base):
        if d["issue"] != mine and d.get("phase") == "implementing":
            found[d["issue"]] = (base, feature, True)
    refs = (git("for-each-ref", "--format=%(refname:short)", f"--no-merged={base}",
                "refs/remotes/origin/spec/") or "").split()
    for ref in refs:
        tail = ref.rsplit("/", 1)[-1]
        if not tail.isdigit() or int(tail) == mine:
            continue
        for feature, d in specs_at(ref):
            if d["issue"] != int(tail):
                continue
            if d.get("phase") == "done":
                found.pop(d["issue"], None)
            else:
                found[d["issue"]] = (ref, feature, past(d))
    return found


def main(argv):
    if len(argv) != 2 or argv[1].startswith("-"):
        sys.exit("用法：.factory/spec-overlap.py <feature>")
    here = Path("specs") / argv[1]
    spec = json.loads((here / "spec.json").read_text(encoding="utf-8"))
    if spec.get("phase") in ("implementing", "done") or \
            not ((spec.get("approvals") or {}).get("design") or {}).get("generated"):
        return 0

    def read(name):
        path = here / name
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    design, tasks, mine = read("design.md"), read("tasks.md"), spec["issue"]
    ours = files_of(design)
    if not ours:
        return 0
    todo = []
    for number, (ref, feature, done) in sorted(others(mine, default_branch()).items()):
        their_design = git("show", f"{ref}:specs/{feature}/design.md") or ""
        their_tasks = git("show", f"{ref}:specs/{feature}/tasks.md") or ""
        theirs = files_of(their_design)
        shared = [f for f in ours if f in theirs]
        if not shared or answered(number, design, tasks):
            continue
        # 誰先加。兩邊要算出同一個答案，不然互相掛 blocked-by，兩邊都不會開工。
        # 對方已經寫過怎麼處理，順序就照編號定了；對方沒寫過而 tasks 已經寫出來，它不會再比對，所以它先。
        first = number if (done and not answered(mine, their_design, their_tasks)) \
            else min(number, mine)
        todo.append((number, feature, first, shared, theirs, their_tasks))
    if not todo:
        return 0

    print(f"這一份（#{mine}）要改的檔案，跟還沒做完的規格重疊，還沒寫怎麼處理：")
    for number, feature, first, shared, theirs, their_tasks in todo:
        print(f"\n### #{number} {feature}。加同一個東西的話，**#{first} 先加**")
        for path in shared:
            print(f"\n{path}")
            for line in theirs[path][:LINES_MAX]:
                print(f"  對方 design：{line[:300]}")
            # tasks.md 常常只寫檔名，不寫整條路徑。
            name = re.compile(rf"(?<![\w-]){re.escape(path.rsplit('/', 1)[-1])}")
            for line in [l.strip() for l in their_tasks.splitlines() if name.search(l)][:LINES_MAX]:
                print(f"  對方 tasks：{line[:300]}")
    print(f"""
在 design.md（這一道是 tasks 就寫在 tasks.md 最後）加一節「## {HEADING}」，上面每一個 #編號 一列：

| 規格 | 加的是同一個東西嗎 | 怎麼辦 |
|---|---|---|
| #N | 是：<哪一個型別的哪一個欄位，或哪一個函式> | 用同一個名字 <名字>。<誰> 先加，另一邊沿用 |
| #N | 不是，只是改同一個檔案 | 不用等 |

做法見 fac-spec 5.5。寫完再跑一次 push-spec.sh。""")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
