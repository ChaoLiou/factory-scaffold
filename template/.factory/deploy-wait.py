#!/usr/bin/env python3
"""上線站在拉式部署下唯一拿得到的部署工具。寫觸發檔、等狀態檔。
**整檔共用，腳手架維護。雜湊守它。**

為什麼是一支腳本（腳手架 #177）：

拉式部署時生產那一邊自己拉預設分支，上線站跑在 container 裡連不到它。原本上線站
因此跳過觸發與確認，只看技術規格寫了誰確認就關任務。factory-console 的更新 timer
有 70 分鐘每次觸發都沒做事，上線站照樣關了任務，生產停在舊版，沒有人發現。

所以兩邊約好兩個檔案，都在工廠目錄裡，而且路徑定死：

    .factory/deploy/request       上線站寫。生產那一邊盯著它，一變動就跑一次更新
    .factory/deploy/status.json   生產那一邊寫。上線站讀

工人能做的只有寫觸發檔，撐死讓更新提早跑一次 —— 更新照舊只拉預設分支。
狀態檔工人寫不到：上線站的寫檔只開到 .factory/tmp/，觸發檔由這一支寫。

觸發檔的內容（這一支寫）：

    {"commit": "<要上去的 commit>", "issue": <任務編號或 null>, "at": "<UTC ISO 8601>"}

狀態檔的內容（生產那一邊寫，每跑完一次更新就覆寫一次）：

    {"commit": "<現在生產跑的 commit>", "result": "ok" | "rolled_back" | "failed",
     "tried": "<這一次試著換上去的 commit>", "at": "<UTC ISO 8601>"}

算上去了：result 是 ok，而且要上去的 commit 是生產那個 commit 自己或它的祖先；
或者兩者之間只差 specs/ 與 docs/ —— 更新那一邊可能不為只改文件的 commit 重啟。

用法：.factory/deploy-wait.py <commit> [--issue <編號>]

等多久照 factory.json 的 deploy.wait_minutes，沒有那一格就是 15 分鐘。

結束碼：
    0  上去了
    1  生產那一邊寫著換回去了或失敗了
    2  等不到：時間到了狀態檔還沒寫著這一版。生產那一邊可能沒在盯觸發檔
    3  用法錯，或認不得那個 commit
它只印狀態檔的那四個欄位，不印別的。
"""

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / ".factory" / "deploy"
REQUEST = DEPLOY / "request"
STATUS = DEPLOY / "status.json"
WAIT_MINUTES = 15
POLL_SECONDS = 10
DOC_ONLY = ("specs/", "docs/")


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def known(commit):
    return git("cat-file", "-e", f"{commit}^{{commit}}").returncode == 0


def resolve(commit):
    if not known(commit):
        git("fetch", "-q", "origin")
    done = git("rev-parse", "--verify", "-q", f"{commit}^{{commit}}")
    return done.stdout.strip() if done.returncode == 0 else None


def arrived(want, running):
    """生產跑的 running 算不算已經帶著 want。"""
    if not running:
        return False
    running = resolve(running)
    if running is None:
        return False
    if running == want:
        return True
    if git("merge-base", "--is-ancestor", want, running).returncode == 0:
        return True
    if git("merge-base", "--is-ancestor", running, want).returncode == 0:
        names = git("diff", "--name-only", running, want).stdout.split()
        return bool(names) and all(n.startswith(DOC_ONLY) for n in names)
    return False


def read_status():
    try:
        d = json.loads(STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return {k: d.get(k) for k in ("commit", "result", "tried", "at")}


def parse_at(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def wait_minutes():
    try:
        conf = json.loads((ROOT / ".factory" / "factory.json").read_text(encoding="utf-8"))
        return float((conf.get("deploy") or {}).get("wait_minutes", WAIT_MINUTES))
    except (OSError, ValueError, TypeError, AttributeError):
        return WAIT_MINUTES


def main(argv):
    args = argv[1:]
    issue = None
    if "--issue" in args:
        i = args.index("--issue")
        if i + 1 >= len(args) or not args[i + 1].lstrip("#").isdigit():
            print(__doc__)
            return 3
        issue = int(args[i + 1].lstrip("#"))
        del args[i:i + 2]
    if len(args) != 1:
        print(__doc__)
        return 3
    want = resolve(args[0])
    if want is None:
        print(f"認不得 commit {args[0]}。")
        return 3

    asked = datetime.now(timezone.utc).replace(microsecond=0)
    DEPLOY.mkdir(parents=True, exist_ok=True)
    REQUEST.write_text(json.dumps({"commit": want, "issue": issue,
                                   "at": asked.strftime("%Y-%m-%dT%H:%M:%SZ")}) + "\n",
                       encoding="utf-8")
    minutes = wait_minutes()
    print(f"寫了觸發檔 .factory/deploy/request：{want[:12]}。最多等 {minutes:g} 分鐘")

    deadline = time.monotonic() + minutes * 60
    last = None
    while True:
        st = read_status()
        if st != last and st is not None:
            print("狀態檔：" + json.dumps(st, ensure_ascii=False))
            last = st
        if st and st.get("result") == "ok" and arrived(want, st.get("commit")):
            print("上去了。")
            return 0
        fresh = st and (parse_at(st.get("at")) or asked) >= asked
        if fresh and st.get("result") in ("rolled_back", "failed"):
            print("生產那一邊寫著" + ("換回去了" if st["result"] == "rolled_back" else "失敗了")
                  + "。停下來回報，不要重試、不要回滾。")
            return 1
        if time.monotonic() >= deadline:
            print(f"等了 {minutes:g} 分鐘，狀態檔還沒寫著這一版。"
                  "生產那一邊可能沒在盯觸發檔，或更新卡住了。停下來回報。")
            return 2
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
